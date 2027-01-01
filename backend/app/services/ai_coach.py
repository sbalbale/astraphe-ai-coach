from google.genai import types
from app.config import settings
from app.services import coach_guard
from app.services import coach_tools
from app.services import gemini_quota
from app.services import identifier_scrub
from app.services import plan_import
from app.services import safety_guard
from app.services import session_reference
from app.services.tool_errors import tool_error
from app.services.coach_workout_data import (
    normalize_coach_sport,
    pace_with_unit,
    plan_row_length_and_tss,
    resolve_editable_plan,
    recent_workouts_teaser,
)
from app.services.algorithms import compute_z_score
from app.services.llm_provider import (
    chat_model,
    chat_uses_openai,
    client_for_chat_model,
    gemini_fallback_model,
    get_llm_client,
    is_chat_openai_model,
    resolve_model,
)
from app.services.memory import (
    MEMORY_CONTEXT_RULE,
    memory_data_block,
    retrieve_relevant_memories,
    should_skip_rag_for_message,
)
import logging

logger = logging.getLogger(__name__)
from app.services.time_utils import (
    with_duration_text,
    coerce_timezone_offset_min,
    local_datetime_from_timezone_offset,
)
import asyncio
import json
import os
import re
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable

import httpx
import numpy as np
from supabase import Client
from datetime import date, timedelta


_client = get_llm_client()


def _primary_chat_model(model_name: str | None) -> str:
    """The coach chat's model: the OpenAI-compatible CHAT_MODEL (always the case with the default
    local provider), else the per-user/GEMINI_MODEL id (opt-in Gemini only)."""
    if chat_uses_openai():
        return chat_model()
    return resolve_model(model_name, settings.GEMINI_MODEL)


def _chat_candidates(model_name: str | None) -> list[str]:
    """Primary chat model, plus the Gemini fallback only when Gemini is opted into. With the
    local provider a failure is reported as "coach is busy", never sent on to Google."""
    candidates = [_primary_chat_model(model_name)]
    fb = gemini_fallback_model()
    if fb and fb not in candidates:
        candidates.append(fb)
    return candidates

def _should_fallback_chat_model(err_str: str) -> bool:
    """
    True when the primary chat model is likely temporarily overloaded/unavailable.
    We only use this to decide whether to try the configured fallback model.
    """
    s = (err_str or "").lower()
    return any(
        k in s
        for k in (
            "503",
            "unavailable",
            "high demand",
            "overloaded",
            "resource exhausted",
            "quota exceeded",
            # A hung request (httpx "The read operation timed out", Google's 504) is the
            # primary model being slow, so the fallback model is worth a try.
            "timed out",
            "timeout",
            "504",
            "deadline_exceeded",
        )
    )

# The coach prompt file is ~30 KB and read on every turn. Keep the text keyed by path and
# (mtime, size) so an edit on disk is still picked up on the next turn without a restart.
# One tuple, replaced whole, so concurrent turns never see a half-updated entry.
_coach_instructions_cache: tuple[str, int, int, str] | None = None


# Added to the coach prompt when LLM_SCRUB_IDENTIFIERS is on (llm_provider scrubs them out).
IDENTIFIERS_WITHHELD_NOTE = (
    "Privacy: the athlete's name and contact details are withheld from you and appear as "
    "placeholders like [athlete], [email] or [phone]. Don't address the athlete by name and "
    "don't ask for their name, email, phone number or address. Never copy a placeholder into a "
    "saved memory, workout title or note."
)


def load_coach_instructions() -> str:
    text = _read_coach_instructions()
    if settings.LLM_SCRUB_IDENTIFIERS:
        return f"{text}\n\n{IDENTIFIERS_WITHHELD_NOTE}"
    return text


def _read_coach_instructions() -> str:
    global _coach_instructions_cache
    prompt_file = settings.PROMPTS_DIR / settings.COACH_PROMPT_FILE
    key = str(prompt_file)
    try:
        st = os.stat(prompt_file)
        cached = _coach_instructions_cache
        if cached and cached[0] == key and cached[1] == st.st_mtime_ns and cached[2] == st.st_size:
            return cached[3]
        with open(prompt_file, "r", encoding="utf-8") as f:
            text = f.read()
            # Stamp the metadata of the file actually read (an atomic replace between the
            # stat above and the open would otherwise pair old metadata with new text).
            fst = os.fstat(f.fileno())
        _coach_instructions_cache = (key, fst.st_mtime_ns, fst.st_size, text)
        return text
    except FileNotFoundError:
        _coach_instructions_cache = None
        logger.warning("[coach] prompt file %s not found; using built-in default", prompt_file)
        return (
            "You are Astraphe AI, an AI training assistant. You are not a human, doctor or therapist; "
            "never diagnose or treat, and send anyone with red-flag symptoms to medical care (911 in "
            "an emergency) and anyone thinking of self-harm to the 988 Suicide & Crisis Lifeline."
        )

def _safe_float(v: object) -> float | None:
    try:
        if v is None:
            return None
        return float(v)
    except Exception:  # expected: coercion helper
        return None

def _safe_int(v: object) -> int | None:
    try:
        if v is None:
            return None
        return int(v)
    except Exception:  # expected: coercion helper
        return None

def _summarize_biometrics(db: Client, athlete_id: str, units: str = "metric") -> dict:
    """
    Pull a compact biometrics summary for LLM context.
    Keeps payload small: latest day + 7-day averages where possible.
    Converts units if necessary.
    """
    try:
        bio_res = (
            db.table("biometrics")
            .select(
                "date,hrv_rmssd,resting_hr,sleep_duration_min,sleep_score,recovery_score,readiness_score,"
                "strain_score,spo2_pct,skin_temp"
            )
            .eq("athlete_id", athlete_id)
            .order("date", desc=True)
            .limit(14)
            .execute()
        )
        rows = bio_res.data or []
    except Exception:
        logger.warning("[coach] biometrics query failed", exc_info=True)
        return {"error": "biometrics_query_failed"}

    if not rows:
        return {"available": False}

    def _convert_temp(c: float | None) -> float | None:
        if c is None: return None
        if units == "imperial":
            return round((c * 9/5) + 32, 2)
        return round(c, 2)

    latest = rows[0]
    # Compute 7d averages (use available values only)
    def avg(key: str) -> float | None:
        vals: list[float] = []
        for r in rows[:7]:
            v = _safe_float(r.get(key))
            if v is not None:
                vals.append(v)
        return (sum(vals) / len(vals)) if vals else None

    summary = {
        "available": True,
        "units": "Fahrenheit (°F)" if units == "imperial" else "Celsius (°C)",
        "latest": {
            "date": latest.get("date"),
            "hrv_rmssd": _safe_float(latest.get("hrv_rmssd")),
            "resting_hr": _safe_int(latest.get("resting_hr")),
            "sleep_duration_min": _safe_int(latest.get("sleep_duration_min")),
            "sleep_score": _safe_int(latest.get("sleep_score")),
            "recovery_score": _safe_int(latest.get("recovery_score")),
            "readiness_score": _safe_int(latest.get("readiness_score")),
            "strain_score": _safe_int(latest.get("strain_score")),
            "spo2_pct": _safe_float(latest.get("spo2_pct")),
            "skin_temp": _convert_temp(_safe_float(latest.get("skin_temp"))),
        },
        "avg_7d": {
            "hrv_rmssd": avg("hrv_rmssd"),
            "resting_hr": avg("resting_hr"),
            "sleep_duration_min": avg("sleep_duration_min"),
            "sleep_score": avg("sleep_score"),
            "recovery_score": avg("recovery_score"),
            "readiness_score": avg("readiness_score"),
            "strain_score": avg("strain_score"),
            "spo2_pct": avg("spo2_pct"),
            "skin_temp": _convert_temp(avg("skin_temp")),
        },
    }

    # Add simple deltas vs 7d avg for the most important signals
    for k in ("hrv_rmssd", "resting_hr", "sleep_duration_min", "sleep_score", "recovery_score", "spo2_pct", "skin_temp"):
        lv = _safe_float(summary["latest"].get(k))
        av = _safe_float(summary["avg_7d"].get(k))
        if lv is not None and av is not None:
            summary["delta_vs_7d_avg"] = summary.get("delta_vs_7d_avg", {})
            summary["delta_vs_7d_avg"][k] = round(lv - av, 3)

    return summary

def _summarize_training_load(db: Client, athlete_id: str, current_tss: float = 0.0) -> dict:
    try:
        tss_res = (
            db.table("tss_history")
            .select("date,daily_tss,ctl,atl,tsb")
            .eq("athlete_id", athlete_id)
            .order("date", desc=True)
            .limit(1)
            .execute()
        )
        latest = tss_res.data[0] if (tss_res and tss_res.data) else None
    except Exception:
        logger.warning("[coach] tss_history query failed", exc_info=True)
        latest = None
        err = "tss_history_query_failed"
    else:
        err = None

    return {
        "most_recent_workout_tss": _safe_float(current_tss) or 0.0,
        "latest_pmc": {
            "date": (latest or {}).get("date"),
            "daily_tss": _safe_float((latest or {}).get("daily_tss")),
            "ctl": _safe_float((latest or {}).get("ctl")),
            "atl": _safe_float((latest or {}).get("atl")),
            "tsb": _safe_float((latest or {}).get("tsb")),
        } if latest else None,
        "error": err,
    }

def age_band(dob: Any, today: date | None = None) -> str | None:
    """"13-17" or "18+" ("under 13" should never occur: those accounts are blocked) from a date
    of birth; None when unknown. Only the band is ever put in a prompt, never the date itself."""
    from app.services.hr_anchors import age_on

    age = age_on(dob, today or date.today())
    if age is None:
        return None
    if age < 13:
        return "under 13"
    return "13-17" if age < 18 else "18+"


def _summarize_athlete_profile(db: Client, athlete_id: str) -> dict:
    try:
        res = (
            db.table("athletes")
            .select("date_of_birth,gender,timezone_offset_min,resting_hr,hrv_baseline,rhr_baseline,max_hr,threshold_hr,threshold_pace,ftp_watts,weight_kg,measurement_units")
            .eq("id", athlete_id)
            .maybe_single()
            .execute()
        )
        row = (res.data if res else None) or {}
    except Exception:
        logger.warning("[coach] athlete profile query failed", exc_info=True)
        return {"error": "athlete_profile_query_failed"}

    # Data minimization: no name, email or exact date of birth goes to the model. The age band
    # is all the coaching needs (stricter rules for minors).
    return {
        "age_band": age_band(
            row.get("date_of_birth"),
            local_datetime_from_timezone_offset(coerce_timezone_offset_min(row.get("timezone_offset_min"))).date(),
        ),
        "gender": row.get("gender"),
        "measurement_units": row.get("measurement_units", "metric"),
        "timezone_offset_min": row.get("timezone_offset_min"),
        "anchors": {
            "resting_hr": _safe_int(row.get("resting_hr")),
            "rhr_baseline": _safe_int(row.get("rhr_baseline")),
            "hrv_baseline": _safe_float(row.get("hrv_baseline")),
            "max_hr": _safe_int(row.get("max_hr")),
            "threshold_hr": _safe_int(row.get("threshold_hr")),
            "threshold_pace": pace_with_unit(row.get("threshold_pace"), row.get("measurement_units")),
            "ftp_watts": _safe_int(row.get("ftp_watts")),
            "weight_kg": _safe_float(row.get("weight_kg")),
        },
        "anchors_rule": (
            "anchors are the athlete's current profile settings. Use them for every watt, pace and HR "
            "target. They override any FTP, threshold or weight number in memories or earlier messages. "
            "If an anchor is null, ask the athlete or call get_athlete_zones; never guess a number."
        ),
    }

def _load_conversation_history(db: Client, athlete_id: str, conversation_id: str, limit: int = 24) -> list[dict]:
    """
    Loads a small, ordered slice of messages for prompt context.
    """
    try:
        res = (
            db.table("coach_messages")
            .select("role,content,image_urls,attachments,created_at")
            .eq("athlete_id", athlete_id)
            .eq("conversation_id", conversation_id)
            .order("created_at", desc=True)
            .limit(max(1, min(int(limit), 80)))
            .execute()
        )
        rows = res.data or []
        rows.reverse()  # oldest -> newest
        # Keep only the essentials
        out: list[dict] = []
        for r in rows:
            role = r.get("role")
            content = str(r.get("content") or "")
            if role == "ai":
                content = _extract_athlete_message_from_text(content)
            out.append({
                "role": role,
                "content": content,
                "image_urls": r.get("image_urls") or [],
                "attachments": r.get("attachments") or [],
                "created_at": r.get("created_at"),
            })
        return out
    except Exception:
        logger.warning("[coach] conversation history load failed", exc_info=True, extra={"conversation_id": conversation_id})
        return [{"role": "system", "content": "history_load_failed", "image_urls": []}]

# Per-athlete context cache — avoids 3 repeated DB queries across chat messages.
# Keys: athlete_id → (bio, profile, tss_base_dict, expires_at, data_version)
# Held per process, but stamped with the athlete's ``body_version`` from Redis, which
# every data change bumps (app.core.body_cache): a write on the other replica retires
# this copy on the next read. Without Redis, the short TTL is the only bound.
_context_parts_cache: dict[str, tuple[dict, dict, dict, float, str | None]] = {}
_CONTEXT_CACHE_TTL = 600.0
_CONTEXT_CACHE_TTL_NO_REDIS = 60.0


def _data_version(athlete_id: str) -> str | None:
    """The athlete's current body_version, or None when Redis can't say."""
    from app.core.redis import get_sync_redis

    r = get_sync_redis()
    if r is None:
        return None
    try:
        return str(r.get(f"body_version:{athlete_id}") or 0)
    except Exception:
        logger.debug("[coach] body_version read from Redis failed", exc_info=True)
        return None
_TIME_OF_DAY_GREETING_RE = re.compile(r"^\s*good\s+(morning|afternoon|evening)\b[\s,!.:-]*", re.IGNORECASE)


_CONTEXT_CACHE_MAX_ENTRIES = 1024
# Bumped by every invalidate_context_cache: a fetch that started before an invalidation
# must not store what it read (without Redis there is no body_version to catch it).
_context_cache_generation = 0
# Guards _context_parts_cache and _context_cache_generation. Readers run in worker threads
# while syncs invalidate from others; never held across DB or Redis I/O.
_context_cache_lock = threading.Lock()


def _cached_context_parts(athlete_id: str, version: str | None) -> tuple[dict, dict, dict] | None:
    """The cached (biometrics, profile, training_load_base), if still fresh for ``version``."""
    with _context_cache_lock:
        cached = _context_parts_cache.get(athlete_id)
    if not cached:
        return None
    expires_at, cached_version = cached[3], cached[4]
    if version is None and cached_version is not None:
        # Cached while Redis could vouch for it, but Redis can't now: bound staleness to
        # the no-Redis TTL rather than the rest of the 10-minute window.
        expires_at -= _CONTEXT_CACHE_TTL - _CONTEXT_CACHE_TTL_NO_REDIS
    if time.time() < expires_at and (version is None or cached_version == version):
        return cached[0], cached[1], cached[2]
    return None


def _store_context_parts(
    athlete_id: str,
    version: str | None,
    bio: dict,
    profile: dict,
    tss_base: dict,
    generation: int | None = None,
) -> None:
    """Cache freshly fetched parts, stamped with the body_version read *before* the fetch,
    and drop expired entries so the dict stays bounded. Skipped when an invalidation ran
    since ``generation`` was read, and when any part is a swallowed query error (a
    transient DB failure must not be served for the whole TTL)."""
    if any(isinstance(part, dict) and part.get("error") for part in (bio, profile, tss_base)):
        return
    now = time.time()
    ttl = _CONTEXT_CACHE_TTL if version is not None else _CONTEXT_CACHE_TTL_NO_REDIS
    with _context_cache_lock:
        if generation is not None and generation != _context_cache_generation:
            return
        _context_parts_cache[athlete_id] = (bio, profile, tss_base, now + ttl, version)
        if len(_context_parts_cache) > _CONTEXT_CACHE_MAX_ENTRIES // 2:
            for key in [k for k, v in _context_parts_cache.items() if v[3] <= now]:
                del _context_parts_cache[key]
        overflow = len(_context_parts_cache) - _CONTEXT_CACHE_MAX_ENTRIES
        if overflow > 0:
            # Still too many live entries: drop the ones closest to expiry, never the
            # entry just stored (a short no-Redis TTL would otherwise evict it at once).
            others = sorted(
                (kv for kv in _context_parts_cache.items() if kv[0] != athlete_id),
                key=lambda kv: kv[1][3],
            )
            for key, _ in others[:overflow]:
                del _context_parts_cache[key]


def _get_context_parts_cached(db: Client, athlete_id: str) -> tuple[dict, dict, dict]:
    """Return (biometrics, profile, training_load_base) from cache or fetch fresh."""
    with _context_cache_lock:
        generation = _context_cache_generation
    version = _data_version(athlete_id)
    cached = _cached_context_parts(athlete_id, version)
    if cached is not None:
        return cached
    bio = _summarize_biometrics(db, athlete_id)
    profile = _summarize_athlete_profile(db, athlete_id)
    tss_base = _summarize_training_load(db, athlete_id, current_tss=0.0)
    _store_context_parts(athlete_id, version, bio, profile, tss_base, generation)
    return bio, profile, tss_base


def invalidate_context_cache(athlete_id: str) -> None:
    """Call after a data sync so the next message rebuilds context from fresh DB rows."""
    global _context_cache_generation
    with _context_cache_lock:
        _context_cache_generation += 1
        _context_parts_cache.pop(athlete_id, None)


def _time_of_day_greeting(local_now: Any) -> str:
    hour = int(getattr(local_now, "hour", 0))
    if 5 <= hour < 12:
        return "Good morning"
    if 12 <= hour < 18:
        return "Good afternoon"
    return "Good evening"


def _strip_leading_time_of_day_greeting(text: str | None) -> str:
    cleaned = _TIME_OF_DAY_GREETING_RE.sub("", (text or "").strip(), count=1).lstrip()
    if not cleaned:
        return cleaned
    return cleaned[:1].upper() + cleaned[1:]


def _calendar_context_for_offset(timezone_offset_min: int) -> dict[str, Any]:
    local_now = local_datetime_from_timezone_offset(timezone_offset_min)
    today = local_now.date()
    tomorrow = today + timedelta(days=1)
    upcoming_weekdays = {
        (today + timedelta(days=i)).strftime("%A"): (today + timedelta(days=i)).isoformat()
        for i in range(7)
    }
    return {
        "current_local_date": today.isoformat(),
        "current_local_weekday": today.strftime("%A"),
        "current_local_datetime": local_now.isoformat(timespec="seconds"),
        "tomorrow_date": tomorrow.isoformat(),
        "tomorrow_weekday": tomorrow.strftime("%A"),
        "upcoming_weekdays": upcoming_weekdays,
    }


def _athlete_local_calendar(db: Client, athlete_id: str, timezone_offset_min: int | None = None) -> dict[str, Any]:
    if timezone_offset_min is None:
        # Only the stored profile can say; with an offset from the client, skip the lookup.
        _, profile, _ = _get_context_parts_cached(db, athlete_id)
        timezone_offset_min = profile.get("timezone_offset_min")
    return _calendar_context_for_offset(coerce_timezone_offset_min(timezone_offset_min))


_ISO_DATE_RE = re.compile(r"\b\d{4}-\d{2}-\d{2}\b")


def _message_mentions(message: str, word: str) -> bool:
    return bool(re.search(rf"\b{re.escape(word)}\b", message or "", flags=re.IGNORECASE))


def _message_has_explicit_iso_date(message: str) -> bool:
    return bool(_ISO_DATE_RE.search(message or ""))


def _calendar_preface(message: str, calendar: dict[str, Any]) -> str:
    upcoming_weekdays = calendar.get("upcoming_weekdays") or {}
    weekday_lines = "\n".join(
        f"- {weekday}: {iso_date}"
        for weekday, iso_date in upcoming_weekdays.items()
    )
    return (
        "[ATHLETE-LOCAL CALENDAR]\n"
        f"Today is {calendar['current_local_weekday']}, {calendar['current_local_date']}.\n"
        f"Tomorrow is {calendar['tomorrow_weekday']}, {calendar['tomorrow_date']}.\n"
        "Upcoming weekday dates:\n"
        f"{weekday_lines}\n"
        "Resolve relative dates and named weekdays from these values, not from UTC/server timestamps.\n"
        "For follow-up messages, preserve the previously discussed workout date unless the athlete clearly changes it.\n"
        "[ATHLETE MESSAGE]\n"
        f"{message}"
    )


def _normalize_relative_tool_dates(
    tool_name: str,
    args: dict[str, Any],
    *,
    message: str,
    calendar: dict[str, Any],
) -> dict[str, Any]:
    """
    Deterministically correct model-chosen dates for relative workout requests.

    The LLM can still infer dates from UTC or stale chat history. For write tools,
    the backend is the source of truth for common relative dates.
    """
    if tool_name != "schedule_workout":
        return args
    if _message_has_explicit_iso_date(message):
        return args

    # Every day the message names, as dates ("tomorrow" and its weekday name are one day).
    referenced: set[str] = set()
    if _message_mentions(message, "tomorrow") and calendar.get("tomorrow_date"):
        referenced.add(str(calendar["tomorrow_date"]))
    if _message_mentions(message, "today") and calendar.get("current_local_date"):
        referenced.add(str(calendar["current_local_date"]))
    upcoming_weekdays = calendar.get("upcoming_weekdays") or {}
    for weekday, iso_date in upcoming_weekdays.items():
        if _message_mentions(message, weekday):
            referenced.add(str(iso_date))
    if not referenced:
        return args

    model_date: date | None
    try:
        model_date = date.fromisoformat(str(args.get("date") or "").strip()[:10])
    except ValueError:  # expected: model gave no/invalid date
        model_date = None
    claimed_weekday = str(args.get("weekday") or "").strip().lower()
    try:
        today = date.fromisoformat(str(calendar.get("current_local_date"))[:10])
    except ValueError:  # expected: calendar date missing
        today = None
    model_date_usable = model_date is not None and (today is None or model_date >= today)
    if model_date_usable and claimed_weekday and model_date.strftime("%A").lower().startswith(claimed_weekday[:3]):
        # The model named the day itself and it agrees with its date: that's which session it means.
        return args

    target: str | None = None
    if len(referenced) == 1:
        # One day in the message: every session it schedules is about that day.
        target = next(iter(referenced))
    elif not model_date_usable and claimed_weekday:
        # Several days named and the model's date is unusable: take the one its weekday names.
        target = next(
            (d for wd, d in upcoming_weekdays.items() if wd.lower().startswith(claimed_weekday[:3]) and str(d) in referenced),
            None,
        )
    # Several days named and a usable model date: the model knows which session goes where
    # ("legs are toast today, put an easy spin on Friday" keeps the spin on Friday).
    if target is None:
        return args
    normalized = dict(args)
    normalized["date"] = target
    if claimed_weekday:
        normalized["weekday"] = date.fromisoformat(target).strftime("%A")
    return normalized


def _month_day_labels(iso_date: str) -> list[str]:
    try:
        d = date.fromisoformat(iso_date)
    except ValueError:  # expected: not an ISO date
        return []
    suffix = "th" if 11 <= (d.day % 100) <= 13 else {1: "st", 2: "nd", 3: "rd"}.get(d.day % 10, "th")
    base = f"{d.strftime('%B')} {d.day}"
    return [base, f"{base}{suffix}"]


def _calendar_tool_result_reminder(planned_dates: list[str], calendar: dict[str, Any]) -> str | None:
    labels: list[str] = []
    for planned_date in planned_dates:
        if planned_date == calendar.get("tomorrow_date"):
            labels.append(f"{planned_date} is tomorrow ({calendar.get('tomorrow_weekday')}).")
        elif planned_date == calendar.get("current_local_date"):
            labels.append(f"{planned_date} is today ({calendar.get('current_local_weekday')}).")
    if not labels:
        return None
    return (
        "[CALENDAR REMINDER FOR FINAL RESPONSE]\n"
        + " ".join(labels)
        + " Use this wording when confirming scheduled workouts."
    )


def _correct_relative_date_language(text: str, planned_dates: list[str], calendar: dict[str, Any]) -> str:
    corrected = text or ""
    for planned_date in planned_dates:
        if planned_date != calendar.get("tomorrow_date"):
            continue
        corrected = re.sub(r"\b(to|for) today\b", r"\1 tomorrow", corrected, flags=re.IGNORECASE)
        corrected = re.sub(r"\btoday's\b", "tomorrow's", corrected, flags=re.IGNORECASE)
        for label in _month_day_labels(planned_date):
            escaped = re.escape(label)
            corrected = re.sub(
                rf"\btoday(\s*,?\s*)({escaped})",
                r"tomorrow\1\2",
                corrected,
                flags=re.IGNORECASE,
            )
            corrected = re.sub(
                rf"\btoday(\s*\(\s*)({escaped})(\s*\))",
                r"tomorrow\1\2\3",
                corrected,
                flags=re.IGNORECASE,
            )
    return corrected


def _build_system_context(
    db: Client,
    athlete_id: str,
    current_tss: float = 0.0,
    conversation_id: str | None = None,
    memories: list[dict] | None = None,
    timezone_offset_min: int | None = None,
) -> str:
    bio, profile, tss_base = _get_context_parts_cached(db, athlete_id)
    offset = coerce_timezone_offset_min(
        profile.get("timezone_offset_min") if timezone_offset_min is None else timezone_offset_min
    )
    calendar = _calendar_context_for_offset(offset)
    today = calendar["current_local_date"]
    profile = {**profile, "timezone_offset_min": offset}
    # Patch current workout TSS (varies per message) into the cached training load dict.
    training_load = {**tss_base, "most_recent_workout_tss": _safe_float(current_tss) or 0.0}
    ctx: dict = {
        "date": today,
        **calendar,
        "timezone_offset_min": offset,
        "calendar_rules": {
            "today": "Resolve today from current_local_date in the athlete's timezone.",
            "tomorrow": "Resolve tomorrow from tomorrow_date in the athlete's timezone.",
            "named_weekdays": "Resolve weekday names from upcoming_weekdays.",
            "followups": "If the athlete clarifies a plan with words like this, that, it, or all, keep the previously discussed workout date unless they clearly change it.",
            "memory_dates": MEMORY_CONTEXT_RULE,
        },
        "athlete_id": athlete_id,
        "training_load": training_load,
        "biometrics": bio,
        "athlete_profile": profile,
    }
    if conversation_id:
        ctx["conversation"] = {
            "id": conversation_id,
            "recent_messages": _load_conversation_history(db, athlete_id, conversation_id, limit=24),
        }
    recent = recent_workouts_teaser(db, athlete_id, limit=2)
    if recent:
        ctx["recent_workouts"] = recent
    return (
        "[SYSTEM CONTEXT - DO NOT SHOW TO USER]\n" + json.dumps(with_duration_text(ctx), ensure_ascii=False)
        + "\n[END CONTEXT]" + memory_data_block(memories, today)
    )


def detect_anomalies(db: Client, athlete_id: str) -> dict[str, Any] | None:
    """
    Returns a dict with triggered signals if any severe rule fires; otherwise None.
    Thresholds: HRV z < -1.5, sleep_debt > 90 min, RHR > 7d avg + 5, TSB < -30, skin_temp_dev > 0.6°C.
    """
    signals: list[dict[str, Any]] = []

    # --- HRV z (30-row window, 7d EWMA baseline on prior readings; match /v1/athlete/state) ---
    try:
        bio_window_res = (
            db.table("biometrics")
            .select("date,hrv_rmssd,resting_hr,sleep_duration_min,sleep_debt_min,skin_temp")
            .eq("athlete_id", athlete_id)
            .order("date", desc=True)
            .limit(30)
            .execute()
        )
        window_rows = list(reversed(bio_window_res.data or []))
    except Exception:
        logger.warning("[coach] biometrics window query for anomalies failed", exc_info=True)
        window_rows = []

    def _series(field: str) -> np.ndarray:
        vals: list[float] = []
        for r in window_rows:
            v = r.get(field)
            try:
                if v is None:
                    continue
                fv = float(v)
                if fv == 0 and field == "hrv_rmssd":
                    continue
                vals.append(fv)
            except (TypeError, ValueError):  # expected: skip non-numeric sample
                continue
        return np.array(vals, dtype=float) if vals else np.array([], dtype=float)

    hrv_series = _series("hrv_rmssd")
    latest_row = window_rows[-1] if window_rows else {}
    hrv_latest = latest_row.get("hrv_rmssd")
    if hrv_latest is not None and len(hrv_series) > 0:
        hrv_z, hrv_base, hrv_sd = compute_z_score(
            float(hrv_latest),
            hrv_series[:-1] if len(hrv_series) > 1 else hrv_series,
            span=7,
        )
        if hrv_z < -1.5:
            signals.append({
                "metric": "hrv_z",
                "value": round(hrv_z, 3),
                "threshold": -1.5,
                "hrv_rmssd": float(hrv_latest),
                "baseline_ewma": round(hrv_base, 2) if hrv_base is not None else None,
            })

    # --- Sleep debt ---
    sleep_debt_min = latest_row.get("sleep_debt_min")
    if sleep_debt_min is None:
        sdur = _safe_int(latest_row.get("sleep_duration_min"))
        if sdur is not None:
            sleep_debt_min = max(0, 480 - sdur)
    if sleep_debt_min is not None and float(sleep_debt_min) > 90:
        signals.append({
            "metric": "sleep_debt_min",
            "value": float(sleep_debt_min),
            "threshold": 90,
        })

    # --- RHR & Skin Temp vs 7d average ---
    # Fetch athlete units to report anomalies correctly
    profile = _summarize_athlete_profile(db, athlete_id)
    units = profile.get("measurement_units", "metric")
    
    bio_summary = _summarize_biometrics(db, athlete_id, units=units)
    if bio_summary.get("available"):
        # RHR Check
        lr = _safe_int(bio_summary["latest"].get("resting_hr"))
        av = _safe_float(bio_summary["avg_7d"].get("resting_hr"))
        if lr is not None and av is not None and lr > av + 5:
            signals.append({
                "metric": "resting_hr_delta",
                "resting_hr": lr,
                "avg_7d_rhr": round(av, 1),
                "threshold_bpm_above_avg": 5,
            })
            
        # Skin Temp Check (Actual Deviation)
        # We compare absolute values in Celsius to maintain scientific threshold of 0.6°C
        # but the bio_summary "latest" and "avg_7d" keys are already unit-converted.
        # So we fetch raw values from rows for calculation.
        def _get_raw_avg(key: str) -> float | None:
            vals = [_safe_float(r.get(key)) for r in window_rows[-7:] if _safe_float(r.get(key)) is not None]
            return sum(vals) / len(vals) if vals else None

        raw_latest = _safe_float(latest_row.get("skin_temp"))
        raw_avg = _get_raw_avg("skin_temp")
        
        if raw_latest is not None and raw_avg is not None:
            deviation_c = raw_latest - raw_avg
            if deviation_c > 0.6:
                # Reporting unit-aware values for the LLM
                reported_latest = bio_summary["latest"]["skin_temp"]
                reported_avg = bio_summary["avg_7d"]["skin_temp"]
                reported_unit = "°F" if units == "imperial" else "°C"
                
                signals.append({
                    "metric": "skin_temp_deviation",
                    "deviation_celsius": round(deviation_c, 3),
                    "latest_value": f"{reported_latest}{reported_unit}",
                    "baseline_avg": f"{reported_avg}{reported_unit}",
                    "threshold_celsius": 0.6,
                })

    # --- TSB ---
    tl = _summarize_training_load(db, athlete_id, 0.0)
    pmc = tl.get("latest_pmc") or {}
    tsb_val = _safe_float(pmc.get("tsb"))
    if tsb_val is not None and tsb_val < -30:
        signals.append({
            "metric": "tsb",
            "value": tsb_val,
            "threshold": -30,
        })

    if not signals:
        return None
    return {"triggered": True, "signals": signals}


@identifier_scrub.scoped_to_athlete
def build_initialization_message(
    athlete_id: str,
    db: Client,
    model_name: str | None = None,
    timezone_offset_min: int | None = None,
) -> tuple[str, bool]:
    """
    Proactive first message when chat mounts, or a standard greeting.
    Returns (message_text, is_proactive).
    """
    anomalies = detect_anomalies(db, athlete_id)
    instructions = load_coach_instructions()
    context_block = _build_system_context(
        db,
        athlete_id,
        current_tss=0.0,
        conversation_id=None,
        timezone_offset_min=timezone_offset_min,
    )
    _, profile, _ = _get_context_parts_cached(db, athlete_id)
    offset = coerce_timezone_offset_min(
        profile.get("timezone_offset_min") if timezone_offset_min is None else timezone_offset_min
    )
    local_now = local_datetime_from_timezone_offset(offset)
    greeting = _time_of_day_greeting(local_now)

    if anomalies:
        directive = (
            "[PROACTIVE CHECK]\nThe following severe anomalies were detected (JSON):\n"
            + json.dumps(anomalies, ensure_ascii=False)
            + "\n\nWrite exactly 2–3 sentences. Name the triggering metric(s). Recommend a decisive action. "
            "Do not include a time-of-day greeting such as Good morning, Good afternoon, or Good evening. "
            "Astraphe AI voice: conversational, supportive, and measured. Use emoji only if it adds clear signal; do not make it a default closer. Wrap your final message in <response> ... </response> tags."
        )
    else:
        directive = (
            "[INITIAL GREETING]\nNo severe anomaly triggers fired. "
            "Write at most 2 sentences, context-aware, and cite TSB or HRV from the context. "
            "Do not include a time-of-day greeting such as Good morning, Good afternoon, or Good evening; the server will add the correct local greeting. "
            "Astraphe AI voice: conversational, supportive, and measured. Use emoji only if it adds clear signal; do not make it a default closer. Wrap your final message in <response> ... </response> tags."
        )

    prompt = f"{instructions}\n\n{context_block}\n\n{directive}"
    try:
        candidates: list[str] = _chat_candidates(model_name)

        last_err: Exception | None = None
        text = ""
        for idx, model in enumerate(candidates):
            for attempt in range(3):
                try:
                    gemini_quota.wait_for_slot(model, max_wait_sec=15.0)
                    response = client_for_chat_model(model, _client).models.generate_content(
                        model=model,
                        contents=prompt,
                        config=types.GenerateContentConfig(
                            max_output_tokens=256,
                            temperature=0.35,
                        ),
                    )
                    text = _extract_athlete_message_from_model_output(response)
                    last_err = None
                    break
                except Exception as e:
                    logger.warning("[coach] init message call failed model=%s attempt=%s: %r", model, attempt + 1, e)
                    last_err = e
                    err_str = str(e)
                    is_transient = any(
                        k in err_str
                        for k in ("500", "503", "INTERNAL", "overloaded", "UNAVAILABLE", "high demand")
                    )
                    if attempt < 2 and is_transient:
                        time.sleep(1.0 * (attempt + 1))
                        continue
                    break

            if text and not _is_failed_extraction(text):
                break
            text = ""
            if idx == 0 and len(candidates) > 1 and (
                last_err is None or _should_fallback_chat_model(str(last_err))
            ):
                continue
            break
    except Exception as e:
        logger.warning("[coach] initialization message failed", exc_info=True)
        # Never surface provider errors directly in the UI.
        text = ""
    text = _strip_leading_time_of_day_greeting(text)
    if _is_failed_extraction(text):
        text = ""
    if not anomalies and text:
        text = f"{greeting}. {text}"
    if not text:
        # Deterministic, non-error fallback.
        if anomalies:
            text = "I’m seeing a couple signals that suggest we should keep today low-stress. Want me to propose a recovery-focused plan for the next 24–48 hours?"
        else:
            text = f"{greeting}. What do you want to focus on today—training plan, recovery, or a specific workout?"
    return text, bool(anomalies)


# Photos the athlete attached (coach-uploads bucket). Only the newest user messages with
# photos are sent, to bound tokens and download time.
_IMAGE_MESSAGES_SENT = 2
_IMAGES_PER_TURN = 6
_MAX_IMAGE_BYTES = 8 * 1024 * 1024
_IMAGE_MIME = {
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "png": "image/png",
    "webp": "image/webp",
    "heic": "image/heic",
    "heif": "image/heif",
}
# Photos one chat message may carry, and the longest URL accepted for one (a signed
# storage URL is ~400-700 characters).
MAX_IMAGES_PER_MESSAGE = _IMAGES_PER_TURN
MAX_IMAGE_URL_LENGTH = 2048
_UPLOAD_URL_PATH_RE = re.compile(r"/storage/v1/object/(sign|public|authenticated)/coach-uploads/(.+)")
# Object path segments and signed-URL tokens: plain characters only. No '%' (so no
# encoded traversal), no backslashes, nothing a URL parser could reinterpret.
_UPLOAD_SEGMENT_RE = re.compile(r"[A-Za-z0-9._-]+")
_UPLOAD_TOKEN_RE = re.compile(r"[A-Za-z0-9._-]+")


@dataclass(frozen=True)
class CoachUpload:
    """A validated chat photo: its object path in coach-uploads and, for a signed URL, its token."""
    path: str
    token: str | None


def _url_host(url: str | None) -> str:
    from urllib.parse import urlsplit

    try:
        return (urlsplit(url or "").hostname or "").lower()
    except ValueError:  # expected: malformed URL
        return ""


def _allowed_upload_hosts() -> set[str] | None:
    """Hosts a chat photo URL may name: our Supabase (and its public address, when the
    backend reaches it internally). None when no public URL is configured: the stored
    URL's host then isn't checked (downloads always go to settings.SUPABASE_URL anyway)."""
    if not settings.SUPABASE_PUBLIC_URL:
        return None
    return {h for h in (_url_host(settings.SUPABASE_URL), _url_host(settings.SUPABASE_PUBLIC_URL)) if h}


def parse_coach_upload_url(url: Any, owner_uid: str | None = None) -> CoachUpload | None:
    """
    Validate a chat photo URL once, completely, and return what to download, else None.

    Accepted: https (plain http only in development), no userinfo or fragment, the
    configured Supabase host (see _allowed_upload_hosts), path exactly
    /storage/v1/object/{sign|public|authenticated}/coach-uploads/coach/<uid>/..., every
    segment plain characters (no '.', '..' or percent-encoding), and for a signed URL
    exactly one plain `token`. With `owner_uid`, <uid> must be that user (their own folder).
    """
    from urllib.parse import parse_qs, urlsplit

    if not isinstance(url, str) or not url or len(url) > MAX_IMAGE_URL_LENGTH:
        return None
    if any(ord(c) <= 0x20 or ord(c) == 0x7F or c == "\\" for c in url):
        return None
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
        has_userinfo = parts.username is not None or parts.password is not None
    except ValueError:  # expected: malformed URL
        return None
    scheme = parts.scheme.lower()
    if scheme != "https" and not (scheme == "http" and settings.APP_ENV == "development"):
        return None
    if not host or has_userinfo or parts.fragment:
        return None
    allowed = _allowed_upload_hosts()
    if allowed is not None and host not in allowed:
        return None
    m = _UPLOAD_URL_PATH_RE.fullmatch(parts.path)
    if not m:
        return None
    kind, path = m.groups()
    segs = path.split("/")
    if len(segs) < 3 or segs[0] != "coach":
        return None
    if any(seg in (".", "..") or not _UPLOAD_SEGMENT_RE.fullmatch(seg) for seg in segs):
        return None
    if owner_uid is not None and segs[1] != owner_uid:
        return None
    token: str | None = None
    if kind == "sign":
        tokens = parse_qs(parts.query, keep_blank_values=True).get("token") or []
        if len(tokens) != 1 or not _UPLOAD_TOKEN_RE.fullmatch(tokens[0]):
            return None
        token = tokens[0]
    return CoachUpload(path=path, token=token)


def _coach_upload_path(url: str, owner_uid: str | None = None) -> str | None:
    """Object path inside the coach-uploads bucket for a valid chat photo URL, else None."""
    upload = parse_coach_upload_url(url, owner_uid)
    return upload.path if upload else None


def _download_upload(db: Any, upload: CoachUpload) -> bytes | None:
    """Fetch a validated chat photo. The app stores signed URLs (the bucket is private);
    their token grants read access to that one object. The request is rebuilt from the
    validated path and token and always goes to our own Supabase (settings.SUPABASE_URL),
    never to the host in the stored URL. Without a token, the athlete's client is used."""
    if upload.token:
        r = httpx.get(
            f"{settings.SUPABASE_URL.rstrip('/')}/storage/v1/object/sign/coach-uploads/{upload.path}?token={upload.token}",
            timeout=15.0,
            follow_redirects=False,
        )
        r.raise_for_status()
        return r.content
    return db.storage.from_("coach-uploads").download(upload.path)


def _athlete_user_id(db: Any, athlete_id: str) -> str | None:
    """The auth user id (the coach-uploads/coach/<uid>/ folder) for an athlete, or None."""
    try:
        res = db.table("athletes").select("user_id").eq("id", athlete_id).limit(1).execute()
        rows = getattr(res, "data", None) or []
        uid = rows[0].get("user_id") if rows else None
        return str(uid) if uid else None
    except Exception as e:  # noqa: BLE001
        logger.warning("[coach] owner lookup for images failed athlete_id=%s: %r", athlete_id, e)
        return None


def _image_loader(db: Any, athlete_id: str) -> Callable[[list[str]], list[types.Part]]:
    """_load_image_parts bound to this athlete's own upload folder (looked up once, lazily)."""
    owner: dict[str, str | None] = {}

    def load(urls: list[str]) -> list[types.Part]:
        if "uid" not in owner:
            owner["uid"] = _athlete_user_id(db, athlete_id)
        if not owner["uid"]:
            return []
        return _load_image_parts(db, urls, owner_uid=owner["uid"])

    return load


def _load_image_parts(
    db: Any, urls: list[str], limit: int = _IMAGES_PER_TURN, *, owner_uid: str | None
) -> list[types.Part]:
    parts: list[types.Part] = []
    for url in urls:
        if len(parts) >= limit:
            break
        upload = parse_coach_upload_url(url, owner_uid)
        if not upload:
            continue
        mime = _IMAGE_MIME.get(upload.path.rsplit(".", 1)[-1].lower())
        if not mime:
            continue
        try:
            data = _download_upload(db, upload)
        except Exception as e:
            logger.warning("[coach] image download failed path=%s: %r", upload.path, e)
            continue
        if not data or len(data) > _MAX_IMAGE_BYTES:
            continue
        parts.append(types.Part.from_bytes(data=data, mime_type=mime))
    return parts


# Document text replayed from earlier messages, newest first, across the whole history.
_HISTORY_DOC_CHARS = 60000


def _attachment_preface(history: list[dict]) -> dict[int, str]:
    """Per history index, the attached documents' text to put before that user message.

    The newest user message is skipped: it is the one being answered, and its documents
    already ride along with the current turn's message. Older documents are replayed
    newest first until _HISTORY_DOC_CHARS, so a plan uploaded a few turns ago stays visible.
    """
    last_user = max((i for i, r in enumerate(history) if r.get("role") == "user"), default=-1)
    budget = _HISTORY_DOC_CHARS
    out: dict[int, str] = {}
    for i in range(len(history) - 1, -1, -1):
        r = history[i]
        if i == last_user or r.get("role") != "user":
            continue
        parts: list[str] = []
        for d in r.get("attachments") or []:
            if not isinstance(d, dict):
                continue
            text = str(d.get("content") or "")
            name = str(d.get("name") or "document")
            if budget <= 0 or not text:
                parts.append(f"[ATTACHED DOCUMENT: {coach_guard.neutralize_markers(name)} (text omitted)]")
                continue
            text = text[:budget]
            budget -= len(text)
            parts.append(coach_guard.document_block(name, text))
        if parts:
            out[i] = "\n\n".join(parts)
    return out


def _history_to_gemini_contents(
    history: list[dict],
    image_parts: Callable[[list[str]], list[types.Part]] | None = None,
) -> list[types.Content]:
    """Map coach_messages rows to Gemini Content (user / model).

    With `image_parts`, the photos on the newest user messages are sent as image parts
    (they used to be stored and shown in the chat but never reached the model).
    """
    out: list[types.Content] = []
    with_images: set[int] = set()
    if image_parts is not None:
        for i in range(len(history) - 1, -1, -1):
            if len(with_images) >= _IMAGE_MESSAGES_SENT:
                break
            if history[i].get("role") == "user" and history[i].get("image_urls"):
                with_images.add(i)
    for idx, raw_role, content in _history_rows_for_model(history):
        grole = "user" if raw_role == "user" else "model"
        parts = [types.Part.from_text(text=content)]
        if idx in with_images and image_parts is not None:
            parts.extend(image_parts(list(history[idx].get("image_urls") or [])))
        out.append(types.Content(role=grole, parts=parts))
    return out


def _history_rows_for_model(history: list[dict]) -> list[tuple[int, str, str]]:
    """(index, role, text) of the history rows that become model `contents`, in order:
    user/ai rows with text (a document preface counts), AI text extracted from its tags."""
    docs_before = _attachment_preface(history)
    rows: list[tuple[int, str, str]] = []
    for idx, r in enumerate(history):
        raw_role = (r.get("role") or "").strip()
        content = (r.get("content") or "").strip()
        if idx in docs_before:
            content = f"{docs_before[idx]}\n\n[ATHLETE MESSAGE]\n{content}"
        if not content:
            continue
        if raw_role not in ("user", "ai"):
            continue
        if raw_role == "ai":
            content = _extract_athlete_message_from_text(content).strip()
            if not content:
                continue
        rows.append((idx, raw_role, content))
    return rows


def _extract_grounding_sources(response: Any) -> list[dict[str, str]]:
    """Parse Google Search grounding chunks into citation dicts for the client."""
    sources: list[dict[str, str]] = []
    seen: set[str] = set()
    try:
        cands = getattr(response, "candidates", None)
        if not cands:
            return []
        cand0 = cands[0]
        gmd = getattr(cand0, "grounding_metadata", None)
        if gmd is None:
            return []
        chunks = getattr(gmd, "grounding_chunks", None) or []
        for chunk in chunks:
            web = getattr(chunk, "web", None)
            if web is None:
                continue
            title = getattr(web, "title", None) or ""
            uri = getattr(web, "uri", None) or getattr(web, "url", None) or ""
            uri = uri.strip()
            if not uri or uri in seen:
                continue
            seen.add(uri)
            sources.append({"title": str(title).strip(), "url": uri})
    except Exception:
        logger.warning("[coach] parsing grounding sources failed", exc_info=True)
        return sources
    return sources


def _extract_non_thought_text_from_response(
    response: Any,
    *,
    allow_text_fallback: bool = True,
) -> str:
    """
    Join visible text parts from a Gemini response while dropping thought parts.

    Some Gemini thinking models expose reasoning as `part.thought=True`; Gemma-style
    models may not, so this is one layer before the XML/fallback sanitizer.

    When every structured part is thought-only, fall back to ``response.text`` or the
    joined thought text so Gemma 4 does not produce empty coach replies.
    """
    text_parts: list[str] = []
    thought_parts: list[str] = []
    saw_structured_parts = False
    try:
        candidates = getattr(response, "candidates", None) or []
        candidate = candidates[0] if candidates else None
        content = getattr(candidate, "content", None) if candidate is not None else None
        parts = getattr(content, "parts", None) or []
        for part in parts:
            saw_structured_parts = True
            if getattr(part, "function_call", None) or getattr(part, "function_response", None):
                continue
            text = getattr(part, "text", None)
            if not text:
                continue
            if getattr(part, "thought", False):
                thought_parts.append(str(text))
                continue
            text_parts.append(str(text))
    except Exception:
        logger.warning("[coach] extracting text parts from response failed", exc_info=True)
        text_parts = []

    joined = "".join(text_parts).strip()
    if joined:
        return joined

    if allow_text_fallback:
        fallback_text = (getattr(response, "text", None) or "").strip()
        if fallback_text:
            return fallback_text

    # Gemma 4 sometimes labels the entire athlete reply as thought=True, with the reply still
    # marked (a <response> block or a "Draft:" line). Anything else in a thought part is
    # reasoning and never reaches the athlete: a Qwen turn that ended mid-thought
    # (reasoning_content, empty content) was sent as the coach's reply. Returning "" lets the
    # caller recover with a proper wrap-up reply.
    if thought_parts:
        thought = "".join(thought_parts).strip()
        return thought if (_RESPONSE_RE.search(thought) or _DRAFT_MARKER_RE.search(thought)) else ""

    if allow_text_fallback and not saw_structured_parts:
        return (getattr(response, "text", None) or "").strip()
    return ""


def _extract_athlete_message_from_model_output(response: Any) -> str:
    """Extract visible model text and pass it to the response parser."""
    raw_text = _extract_non_thought_text_from_response(response)
    return _extract_athlete_message_from_text(raw_text)


_EXTRACTION_FAILURE_MESSAGE = "I encountered an error processing your request."


def _is_failed_extraction(text: str) -> bool:
    cleaned = (text or "").strip()
    return not cleaned or cleaned == _EXTRACTION_FAILURE_MESSAGE


_RESPONSE_RE = re.compile(r"<response>(.*?)</response>", re.DOTALL | re.IGNORECASE)
_SCRATCHPAD_RE = re.compile(r"<scratchpad>.*?</scratchpad>", re.DOTALL | re.IGNORECASE)
_THINK_RE = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)
_THOUGHT_BLOCK_RE = re.compile(r"(?:^|\n)\s*THOUGHT:\s*.*?(?=\n\s*\n|$)", re.DOTALL | re.IGNORECASE)
_READY_MARKER_RE = re.compile(r"\*Ready\.\*", re.IGNORECASE)
_DRAFT_MARKER_RE = re.compile(r"(?:^|\n)\s*(?:\*+\s*)?Draft:\s*", re.IGNORECASE | re.MULTILINE)
_PLANNING_DUMP_MARKERS = (
    "* trigger:",
    "trigger:",
    "* goal:",
    "goal:",
    "* athlete:",
    "athlete:",
    "* current state:",
    "current state:",
    "constraint check:",
    "metric to cite:",
    "* action:",
    "action:",
    "* draft:",
    "draft:",
)


_REASONING_MARKERS = (
    "the athlete",
    "the user",
    "let me ",
    "hmm",
    "i should ",
    "available tools",
    "there's no tool",
    "no tool for",
    "direct tool",
    "write the response",
    "my response",
    "the response",
    "should i ",
)


def _looks_like_reasoning(text: str) -> bool:
    """Prose chain-of-thought in the visible text (no <response> block): it talks about "the
    athlete" and its own process ("Let me...", "Hmm", tools), which a reply to the athlete
    doesn't. Several distinct markers, so a normal reply that says "let me know" passes.
    (Prod: an 8k-character "The athlete said... Hmm... Let me save memories now." was sent.)"""
    low = (text or "").lower()
    return sum(1 for m in _REASONING_MARKERS if m in low) >= 3


def _looks_like_planning_dump(text: str) -> bool:
    low = (text or "").lower()
    if not low:
        return False
    hits = sum(1 for marker in _PLANNING_DUMP_MARKERS if marker in low)
    return hits >= 2 or ("trigger:" in low and "draft:" in low)


def _dedupe_repeated_suffix(text: str) -> str:
    """Gemma sometimes repeats the draft reply inline after an emoji."""
    t = (text or "").strip()
    if len(t) < 80:
        return t
    probe = t[: min(48, len(t))]
    second = t.find(probe, len(probe))
    if second > 0:
        return t[:second].strip()
    return t


def _extract_draft_or_final_reply(text: str) -> str:
    """Pull athlete-facing copy from Gemma-style planning bullet dumps."""
    t = (text or "").strip()
    if not t:
        return ""

    draft_matches = list(_DRAFT_MARKER_RE.finditer(t))
    if draft_matches:
        segment = t[draft_matches[-1].end() :].strip()
        segment = re.split(r"\n\s*(?:\*+\s*)?Draft:\s*", segment, maxsplit=1, flags=re.I)[0].strip()
        return _dedupe_repeated_suffix(segment)
    return ""


_COACH_REPLY_START_RE = re.compile(
    r"(?:^|\n)\s*(?:"
    r"Because (?:the |your |with |how )|"
    r"Given how (?:much |your )|"
    r"Hey \w|"
    r"Here is how (?:I )?recommend|"
    r"Here are|"
    r"That \d|"
    r"That (?:is|was|sounds|looks|effort)|"
    r"Your (?:sleep|recovery|HRV|CTL|ATL|TSB|readiness|ride|bike)|"
    r"Sounds like|"
    r"I(?:'m| am) excited|"
    r"To answer your question|"
    r"The short answer|"
    r"Yes(?:,|\s|-)|"
    r"Nice work|"
    r"Looking at your|"
    r"I would (?:actually )?recommend|"
    r"I'd (?:actually )?recommend|"
    r"Light spin only|"
    r"Rest today"
    r")",
    re.IGNORECASE | re.MULTILINE,
)


def _extract_athlete_message_from_text(raw_text: str) -> str:
    """
    Extract the athlete-facing message from XML output or sanitized fallback text.
    """
    raw = (raw_text or "").strip()
    # Reasoning some models write into the visible text: <think>...</think>, or an unclosed
    # <think> (the turn ended mid-thought) where everything after it is reasoning.
    raw = _THINK_RE.sub("", raw)
    if "<think>" in raw.lower():
        raw = raw[: raw.lower().index("<think>")]
    raw = raw.strip()
    if not raw:
        return ""

    # Primary contract: only text inside the final <response> reaches the athlete.
    matches = list(_RESPONSE_RE.finditer(raw))
    if matches:
        cleaned = _strip_internal_reasoning(matches[-1].group(1))
        return cleaned or _EXTRACTION_FAILURE_MESSAGE

    raw = _SCRATCHPAD_RE.sub("", raw).strip()
    raw = _THOUGHT_BLOCK_RE.sub("", raw).strip()

    draft = _extract_draft_or_final_reply(raw)
    if draft:
        cleaned = _strip_internal_reasoning(draft)
        if cleaned and not _looks_like_planning_dump(cleaned):
            return cleaned

    cleaned = _strip_internal_reasoning(raw)
    if cleaned and _looks_like_planning_dump(cleaned):
        draft = _extract_draft_or_final_reply(cleaned)
        if draft:
            cleaned = _strip_internal_reasoning(draft)
        elif _looks_like_planning_dump(cleaned):
            cleaned = ""
    if cleaned and _looks_like_reasoning(cleaned):
        # Reasoning with no <response>: not a reply. Failing here lets the caller ask again.
        cleaned = ""
    return cleaned or _EXTRACTION_FAILURE_MESSAGE


def _strip_internal_reasoning(text: str) -> str:
    """
    Backstop sanitizer: if the model emits chain-of-thought style scaffolding, drop it.
    """
    t = _SCRATCHPAD_RE.sub("", (text or "")).strip()
    t = _THOUGHT_BLOCK_RE.sub("", t).strip()
    if not t:
        return ""

    # Model sometimes ends planning with *Ready.* immediately before the athlete reply.
    ready_parts = _READY_MARKER_RE.split(t)
    if len(ready_parts) > 1:
        t = ready_parts[-1].strip()

    # Long inline dumps: jump to the first coach-voice paragraph.
    start = _COACH_REPLY_START_RE.search(t)
    if start:
        prefix = t[: start.start()].lower()
        has_meta_preface = any(
            marker in prefix
            for marker in (
                "the user",
                "user is asking",
                "plan:",
                "constraint check",
                "final response",
                "scratchpad",
            )
        )
        if start.start() > 80 or has_meta_preface:
            t = t[start.start() :].strip()

    bad_prefixes = (
        "user goal:",
        "user wants to",
        "the user is",
        "user is asking",
        "current date",
        "current tsb",
        "current hrv",
        "current ctl",
        "current atl",
        "target race",
        "race context:",
        "race details:",
        "search results",
        "search result",
        "the search results",
        "the race is",
        "water temp",
        "wetsuits are",
        "upcoming load",
        "constraint check",
        "metric to cite",
        "current state",
        "trigger:",
        "goal:",
        "action:",
        "draft:",
        "role:",
        "wait,",
        "actually,",
        "self-correction",
        "drafting the response",
        "drafting final response",
        "response structure:",
        "final check",
        "final response construction",
        "final polish",
        "final plan:",
        "final response:",
        "final response structure:",
        "one more thing:",
        "let's double check",
        "let's refine",
        "let's say they",
        "refining the",
        "table construction:",
        "step 1:",
        "step 2:",
        "step 3:",
        "the priority is",
        "answer directly",
        "acknowledge",
        "validate",
        "address the",
        "provide actionable",
        "remind them",
        "ask if",
        "note that",
        "cite ",
        "include ",
        "use ",
        "make sure",
        "metrics to mention",
        "metric check",
        "mention ",
        "connect to",
        "list ",
        "explain why",
        "since i don't",
        "i will advise",
        "i'll structure",
        "plan:",
        "the pemi loop will likely",
    )

    planning_bullet_markers = (
        "current date",
        "current tsb",
        "current hrv",
        "current ctl",
        "current atl",
        "target race",
        "race context",
        "race details",
        "search results",
        "the race is",
        "water temp",
        "wetsuits are",
        "upcoming load",
        "step 1",
        "step 2",
        "step 3",
        "the user",
        "wait,",
        "trigger",
        "goal:",
        "action:",
        "athlete:",
        "current state",
        "metric to cite",
        "constraint check",
        "final check",
        "final plan",
        "final response",
        "drafting",
        "self-correction",
        "one more thing",
        "let's refine",
        "let's double",
        "pemi loop will likely",
        "simulate the",
        "answer directly",
        "acknowledge",
        "validate",
        "address the",
        "provide actionable",
        "remind them",
        "ask if",
        "note that",
        "cite ",
        "include ",
        "use ",
        "make sure",
        "metrics to mention",
        "metric check",
        "mention ",
        "connect to",
        "explain why",
    )

    lines = [ln.rstrip() for ln in t.splitlines()]

    def is_meta_line(ln: str) -> bool:
        low = ln.strip().lower()
        if not low:
            return False
        if any(low.startswith(p) for p in bad_prefixes):
            return True
        if low.startswith(("current metrics:", "target date:", "timeframe:", "persona:", "rule:", "action requested:")):
            return True
        if re.match(r"^[a-z][a-z0-9 /_-]{2,48}:$", low):
            if any(m in low for m in planning_bullet_markers):
                return True
        if re.match(r"^\*\s+", ln.strip()):
            if any(m in low for m in planning_bullet_markers):
                return True
        if re.match(r"^step\s+\d+:", low):
            return True
        return False

    def looks_like_reply(ln: str) -> bool:
        s = ln.strip()
        if not s:
            return False
        if s.startswith("Day | Discipline | Duration | Intensity/Zone"):
            return True
        if s.startswith("Day\tDiscipline") or s.startswith("Day |"):
            return True
        low = s.lower()
        coach_openings = (
            "because the ",
            "because your ",
            "because with ",
            "given how ",
            "hey ",
            "here is how",
            "here are",
            "that ",
            "your ",
            "sounds like",
            "to answer your question",
            "the short answer",
            "yes,",
            "yes ",
            "nice work",
            "looking at your",
            "i would ",
            "i'd ",
            "light spin",
            "rest today",
        )
        if any(low.startswith(o) for o in coach_openings):
            return True
        metric_meta_prefixes = (
            "remind them",
            "ask if",
            "mention ",
            "metric check",
            "metrics to mention",
            "constraint check",
            "cite ",
            "include ",
            "use ",
            "note that",
            "make sure",
        )
        if (
            any(k in low for k in ("ctl", "atl", "tsb", "hrv", "rmssd", "sleep score"))
            and (("." in s) or (":" in s))
            and not any(low.startswith(p) for p in metric_meta_prefixes)
        ):
            return True
        return False

    first_reply_idx = next((idx for idx, ln in enumerate(lines) if looks_like_reply(ln)), None)
    if first_reply_idx is not None and first_reply_idx > 0:
        prior = lines[:first_reply_idx]
        saw_meta_preface = any(
            is_meta_line(ln)
            or ln.strip().lower().startswith(("the user", "user "))
            for ln in prior
        )
        if saw_meta_preface:
            return "\n".join(ln for ln in lines[first_reply_idx:] if ln.strip()).strip()

    i = 0
    while i < len(lines):
        if looks_like_reply(lines[i]):
            break
        if not lines[i].strip() or is_meta_line(lines[i]):
            i += 1
            continue
        low = lines[i].strip().lower()
        draft_match = re.match(r"^(?:\*+\s*)?draft:\s*(.+)$", lines[i].strip(), re.I)
        if draft_match and draft_match.group(1).strip():
            return _dedupe_repeated_suffix(draft_match.group(1).strip())
        if low.startswith(("wait", "actually", "final")) or (
            low.startswith("draft:") and not draft_match
        ) or (
            low.startswith("the user") and "asking" in low
        ):
            i += 1
            continue
        break

    out = "\n".join(ln for ln in lines[i:] if ln.strip()).strip()
    if out and not _looks_like_planning_dump(out):
        return out

    if _looks_like_planning_dump(t):
        draft = _extract_draft_or_final_reply(t)
        if draft:
            return _dedupe_repeated_suffix(draft)
        return ""

    return t



def _coach_progress(
    progress_callback: Callable[[dict[str, Any]], None] | None,
    status: str,
    **extra: Any,
) -> None:
    if progress_callback is None:
        return
    try:
        progress_callback({"status": status, **extra})
    except Exception:
        logger.warning("[coach] progress callback failed status=%s", status, exc_info=True)

# Tool names whose handlers actually write data (see coach_tools.TOOL_HANDLERS).
# Used only to word the post-tool-call failure fallback honestly — claiming
# "I updated your status" is fine if one of these just ran, but false (and
# misleading) if the hop only ran read-only lookups.
def _tool_names_from_last_function_response(contents: list) -> list[str]:
    """
    Scan `contents` backwards for the most recent turn carrying
    function_response parts, and return the tool name(s) those responses
    are for.

    Needed for two cases `contents[-1]` alone misses (Copilot review on
    PR #17):
    - A calendar reminder turn (see _calendar_tool_result_reminder) can be
      appended right after a function_response turn, so contents[-1] is
      plain text with no function_response by the time the *next* hop's
      call fails — the actual tool result is one turn further back.
    - The deterministic clear_training_plans backstop below injects a
      function_response directly, without ever going through the model's
      own function_call path, so last_tool_names (only populated from
      model-issued calls) never sees it.

    Every hop transition only happens because the previous hop called at
    least one tool (the loop returns immediately on plain text), so the
    most recent function_response turn is always the one relevant to
    *this* failure — there's no risk of picking up a stale tool call from
    several hops back.
    """
    for content in reversed(contents):
        parts = getattr(content, "parts", None) or []
        names = [
            getattr(p.function_response, "name", None)
            for p in parts
            if getattr(p, "function_response", None) is not None
        ]
        names = [n for n in names if n]
        if names:
            return names
    return []


# Canned replies get_coach_response_agentic returns (rather than raising) when it can't finish.
# Callers that send the reply somewhere a person didn't ask for it (the post-workout debrief)
# check COACH_FAILURE_REPLIES so an error message is never sent as if it were a coaching note.
COACH_PARTIAL_ERROR_REPLY = (
    "I went ahead and made that change, but hit an error putting together "
    "the full explanation. Let me know if you'd like me to try again."
)
COACH_ERROR_REPLY = (
    "Sorry, I ran into an error putting that response together. "
    "Could you try asking again?"
)
COACH_INCOMPLETE_REPLY = "Unable to complete coach response."
# The self-hosted model failed or isn't reachable. Said instead of passing the turn to another
# provider (no Gemini fallback with the local provider).
COACH_BUSY_REPLY = "The coach is busy right now. Please try again in a minute."

SCRATCHPAD_UNAVAILABLE_NOTE = (
    "\n\n[SESSION NOTE: The internal_scratchpad tool is not available in this session. Do your "
    "reasoning silently (never print it), call only the tools you actually need, and then give "
    "your final answer in the <response> block.]"
)
COACH_FAILURE_REPLIES = frozenset({COACH_PARTIAL_ERROR_REPLY, COACH_ERROR_REPLY, COACH_INCOMPLETE_REPLY, COACH_BUSY_REPLY})

_WRAP_UP_NOTE = (
    "[SYSTEM] You have used all tool calls for this message. Do not call tools. Reply to the "
    "athlete now: say plainly what you did (from the tool results above, with dates), what is "
    "not done yet, and offer to continue in the next message."
)


# Gemini 3 rejects a request whose earlier function_call parts carry no thought_signature, and
# tool calls made by the self-hosted chat model never have one. Google's documented placeholder
# for history that came from another model lets Gemini take over a turn mid-way.
_PLACEHOLDER_THOUGHT_SIGNATURE = b"skip_thought_signature_validator"

# Seconds of a turn's time budget kept for the Gemini fallback, and the shortest request the
# self-hosted chat model is still given (below that the step goes straight to Gemini).
_FALLBACK_RESERVE_SEC = 30.0
_MIN_CHAT_MODEL_TIMEOUT_SEC = 15.0


def _unsigned_function_call(part: Any) -> bool:
    return getattr(part, "function_call", None) is not None and not getattr(part, "thought_signature", None)


def _as_genai_part(part: Any) -> types.Part | None:
    if isinstance(part, types.Part):
        return part
    if getattr(part, "function_call", None) is not None:
        return types.Part(function_call=part.function_call)
    if getattr(part, "function_response", None) is not None:
        return types.Part(function_response=part.function_response)
    text = getattr(part, "text", None)
    return types.Part(text=text, thought=bool(getattr(part, "thought", False)) or None) if text else None


def _contents_for_gemini(contents: Any) -> Any:
    """`contents` as sent to Gemini: function calls without a thought_signature (made by the
    self-hosted chat model earlier in the turn) get the placeholder signature. Real Gemini
    signatures are kept; `contents` itself is not changed."""
    if isinstance(contents, str):
        return contents
    out = []
    for c in contents:
        parts = list(getattr(c, "parts", None) or [])
        if not any(_unsigned_function_call(p) for p in parts):
            out.append(c)
            continue
        new_parts: list[types.Part] = []
        for p in parts:
            if _unsigned_function_call(p):
                new_parts.append(types.Part(function_call=p.function_call, thought_signature=_PLACEHOLDER_THOUGHT_SIGNATURE))
            else:
                gp = _as_genai_part(p)
                if gp is not None:
                    new_parts.append(gp)
        out.append(types.Content(role=getattr(c, "role", None) or "model", parts=new_parts))
    return out


def _generate(model: str, contents: Any, config: Any, *, timeout: float | None = None) -> Any:
    """One chat model call: the self-hosted chat model (with a per-request timeout) or Gemini
    (with placeholder signatures on the self-hosted model's tool calls)."""
    client = client_for_chat_model(model, _client)
    if is_chat_openai_model(model):
        kwargs = {"timeout": timeout} if timeout else {}
        return client.models.generate_content(model=model, contents=contents, config=config, **kwargs)
    return client.models.generate_content(model=model, contents=_contents_for_gemini(contents), config=config)


def _usage_summary(resp: Any) -> dict[str, Any]:
    """Token counts (and server timings, for the self-hosted model) of one model response."""
    if resp is None:
        return {}
    usage = getattr(resp, "usage", None)
    if isinstance(usage, dict):
        return usage
    meta = getattr(resp, "usage_metadata", None)
    if meta is None:
        return {}
    out = {
        "prompt_tokens": getattr(meta, "prompt_token_count", None),
        "cached_tokens": getattr(meta, "cached_content_token_count", None),
        "output_tokens": getattr(meta, "candidates_token_count", None),
        "thought_tokens": getattr(meta, "thoughts_token_count", None),
    }
    return {k: v for k, v in out.items() if isinstance(v, int) and not isinstance(v, bool)}


def _log_model_call(hop: Any, model: str, started: float, resp: Any = None, error: Exception | None = None) -> None:
    ms = round((time.perf_counter() - started) * 1000)
    u = _usage_summary(resp) if error is None else {}
    server_ms = u.get("server_ms")
    # Wall time the server spent not working on this request: queueing or loading the model.
    wait_ms = max(0, ms - server_ms) if isinstance(server_ms, (int, float)) else None
    logger.info(
        "[coach] model_call hop=%s model=%s ok=%s ms=%s prompt_tokens=%s cached_tokens=%s output_tokens=%s "
        "thought_tokens=%s server_ms=%s wait_ms=%s%s",
        hop, model, error is None, ms, u.get("prompt_tokens"), u.get("cached_tokens"), u.get("output_tokens"),
        u.get("thought_tokens"), server_ms, wait_ms,
        f" error={type(error).__name__}: {str(error)[:300]}" if error is not None else "",
    )


def _chat_model_timeout(turn_deadline: float | None) -> float | None:
    """Timeout for the next self-hosted chat model request: CHAT_REQUEST_TIMEOUT_SEC, capped at
    what is left of the turn minus the Gemini reserve. None when too little is left."""
    cap = float(settings.CHAT_REQUEST_TIMEOUT_SEC)
    if turn_deadline is None:
        return cap
    reserve = _FALLBACK_RESERVE_SEC if gemini_fallback_model() else 0.0
    left = turn_deadline - time.perf_counter() - reserve
    if left < _MIN_CHAT_MODEL_TIMEOUT_SEC:
        return None
    return min(cap, left)


def _wrap_up_after_tool_budget(
    contents: list[types.Content],
    system_instruction: str,
    candidates: list[str],
    turn_deadline: float | None = None,
) -> str:
    wrap = list(contents) + [types.Content(role="user", parts=[types.Part.from_text(text=_WRAP_UP_NOTE)])]
    config = types.GenerateContentConfig(system_instruction=system_instruction, temperature=0.4)
    for model in candidates:
        timeout = None
        if is_chat_openai_model(model):
            timeout = _chat_model_timeout(turn_deadline)
            if timeout is None:
                if model != candidates[-1]:
                    continue
                if not gemini_fallback_model():
                    return ""  # local-only: the turn's time budget is spent
                timeout = float(settings.CHAT_REQUEST_TIMEOUT_SEC)
        started = time.perf_counter()
        try:
            gemini_quota.wait_for_slot(model, max_wait_sec=20.0)
            resp = _generate(model, wrap, config, timeout=timeout)
            _log_model_call("wrap_up", model, started, resp)
        except Exception as e:
            _log_model_call("wrap_up", model, started, error=e)
            logger.warning("[coach] wrap-up call failed model=%s: %r", model, e)
            continue
        text = _extract_athlete_message_from_text(_extract_non_thought_text_from_response(resp))
        if text.strip() and not _is_failed_extraction(text):
            return text
    return ""


# "I've scheduled / added / cleared / moved …", "… into your calendar", "synced to your app".
_PLAN_CHANGE_CLAIM_RE = re.compile(
    r"\b(i(?:'| ha)ve|i just|i)\s+(?:\w+\s+){0,6}?"
    r"(scheduled|added|cleared|populated|loaded|moved|swapped|replaced|updated|built|mapped out|put|deleted|"
    r"removed|logged|rescheduled|copied|rebuilt|trimmed|shortened|lengthened|adjusted|edited|changed|modified|"
    r"pushed|integrated|programmed|set up|locked in|uploaded|created)\b"
    r"|\b(synced|saved|added|scheduled|loaded|populated|pushed|integrated|locked in|uploaded)\s+(?:\w+\s+){0,3}?"
    r"(to|into|in|on)\s+(your\s+)?(app\s+)?(calendar|plan|app|training plan)\b"
    r"|\b(now\s+)?live (on|in) your\b"
    r"|\b(fully|now)\s+(populated|scheduled|loaded|locked in)\b"
    r"|\bcheck your (calendar|plan)\b",
    re.IGNORECASE,
)

# A claim needs one of these to have actually run (a clear alone doesn't fill a calendar).
_CALENDAR_CHANGE_TOOLS = frozenset({
    "copy_planned_workout", "schedule_workout", "schedule_workouts", "update_planned_workout", "delete_planned_workout",
    "clear_training_plans", "import_plan",
})
_CALENDAR_NOW_MAX_DAYS = 62
_CALENDAR_NOW_MAX_LINES = 90


def _dates_touched(args: dict[str, Any], result: Any) -> list[str]:
    out: list[str] = []
    for k in ("date", "start_date", "end_date", "planned_date", "new_date", "target_date"):
        v = args.get(k)
        if isinstance(v, str) and len(v) >= 10:
            out.append(v[:10])
    for w in args.get("workouts") or []:
        if isinstance(w, dict) and isinstance(w.get("date"), str):
            out.append(w["date"][:10])
    if isinstance(result, dict):
        for k in ("planned_date", "start_date", "end_date"):
            v = result.get(k)
            if isinstance(v, str) and len(v) >= 10:
                out.append(v[:10])
        # update_planned_workout by plan_id: the day is only in the row it returns.
        plan = result.get("plan")
        if isinstance(plan, dict) and isinstance(plan.get("planned_date"), str):
            out.append(plan["planned_date"][:10])
    return out


def _calendar_now_note(db: Any, athlete_id: str, dates: list[str]) -> str | None:
    """What is actually saved for the days just changed: by weekday, then by date. The model
    describes the plan from this instead of from its own idea of what it scheduled (prod:
    'strength on Mon/Wed/Thu' when Wednesday never had one)."""
    try:
        ds = sorted({date.fromisoformat(d) for d in dates})
    except ValueError:  # expected: invalid date strings
        return None
    if not ds:
        return None
    start = ds[0]
    end = min(ds[-1], start + timedelta(days=_CALENDAR_NOW_MAX_DAYS - 1))
    try:
        rows = (
            db.table("training_plans")
            .select("planned_date,title,sport,duration_min,status,structure,primary_zone,target_tss")
            .eq("athlete_id", athlete_id)
            .gte("planned_date", start.isoformat())
            .lte("planned_date", end.isoformat())
            .order("planned_date")
            .execute()
        ).data or []
    except Exception:
        logger.warning("[coach] planned sessions lookup for calendar note failed", exc_info=True)
        return None
    if not isinstance(rows, list):
        return None
    by_weekday: dict[str, dict[str, int]] = {}
    lines: list[str] = []
    for r in rows:
        try:
            d = date.fromisoformat(str(r.get("planned_date"))[:10])
        except ValueError:  # expected: skip row with bad date
            continue
        title = str(r.get("title") or "Session")
        wd = d.strftime("%A")
        by_weekday.setdefault(wd, {})
        by_weekday[wd][title] = by_weekday[wd].get(title, 0) + 1
        if len(lines) < _CALENDAR_NOW_MAX_LINES:
            # The length the app shows (from the blocks), not the stored column.
            minutes, _ = plan_row_length_and_tss(db, athlete_id, r)
            lines.append(f"{d:%a} {d.isoformat()}: {title} ({r.get('sport')}, {minutes} min)")
    order = ["Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday"]
    pattern = [
        f"{wd}: " + "; ".join(f"{t} x{n}" for t, n in sorted(by_weekday[wd].items(), key=lambda x: -x[1]))
        if wd in by_weekday
        else f"{wd}: nothing"
        for wd in order
    ]
    more = f"\n… {len(rows) - len(lines)} more" if len(rows) > len(lines) else ""
    return (
        f"[CALENDAR NOW: what is actually saved for {start.isoformat()} to {end.isoformat()} after your changes "
        f"({len(rows)} sessions). When you tell the athlete what the plan looks like, describe only this; "
        "never mention a session or weekday that isn't listed. If it doesn't match what they asked for, fix it "
        "with tools before replying.]\n"
        "By weekday:\n" + "\n".join(pattern) + "\n\nBy date:\n" + "\n".join(lines) + more
    )


_PLAN_WRITE_TOOLS = frozenset({
    "copy_planned_workout", "schedule_workout", "schedule_workouts", "update_planned_workout", "delete_planned_workout",
    "log_workout", "update_workout", "import_plan",
})


_UNSAVED_CLAIM_NOTE = (
    "[SYSTEM] Your reply says you changed the athlete's calendar or plan, but you did not call "
    "any tool this turn, so NOTHING was saved. If the athlete asked for that change, call the tools "
    "now to actually make it (schedule_workouts with every session; to replace a range, call "
    "clear_training_plans first) and reply with what was really saved. If they didn't, "
    "rewrite your reply so it doesn't say anything was changed."
)
_UNSAVED_CLAIM_DISCLAIMER = (
    "_Note: nothing was actually saved to your calendar this time. Ask me again and I'll schedule it._"
)


def _defer_clear(args: dict[str, Any], pending: list[tuple[str, str]]) -> dict[str, Any]:
    start = str(args.get("start_date") or "")[:10]
    end = str(args.get("end_date") or "")[:10]
    try:
        if date.fromisoformat(end) < date.fromisoformat(start):
            return {"error": "end_date must be >= start_date"}
    except ValueError:  # expected: invalid tool arg, reported to the model
        return {"error": "start_date and end_date must be YYYY-MM-DD"}
    pending.append((start, end))
    return {
        "status": "deferred",
        "note": (
            "Nothing deleted yet. When you schedule sessions in this range, the existing sessions on "
            "those same days are replaced; days you don't schedule keep their sessions. To add "
            "sessions, just schedule them."
        ),
    }


def _plan_sport(raw: Any) -> str:
    # The same mapping schedule_workout saves with, so "cycle" replaces a saved "bike".
    return normalize_coach_sport(str(raw or ""))


def _apply_pending_clears(
    db: Any, athlete_id: str, args: dict[str, Any], name: str, pending: list[tuple[str, str]]
) -> list[dict[str, Any]]:
    """Like-for-like replacement within a deferred clear range: on each day about to get a new
    session, delete only the not-done sessions of the same sport. Rescheduling Tuesday's
    strength replaces the old strength session but leaves Tuesday's rowing alone. Returns the
    deleted rows, so _restore_unreplaced can put back the ones whose replacement failed."""
    items = args.get("workouts") if name == "schedule_workouts" else [args]
    wanted: dict[str, set[str]] = {}
    for i in items or []:
        if not isinstance(i, dict):
            continue
        d = str(i.get("date") or "")[:10]
        if d and any(s <= d <= e for s, e in pending):
            wanted.setdefault(d, set()).add(_plan_sport(i.get("sport")))
    if not wanted:
        return []
    existing = (
        db.table("training_plans")
        .select("*")
        .eq("athlete_id", athlete_id)
        .in_("status", ["planned", "modified"])
        .in_("planned_date", sorted(wanted))
        .execute()
    ).data or []
    if not isinstance(existing, list):
        return []
    rows = [
        r
        for r in existing
        if isinstance(r, dict) and _plan_sport(r.get("sport")) in wanted.get(str(r.get("planned_date"))[:10], set())
    ]
    if not rows:
        return []
    db.table("training_plans").delete().eq("athlete_id", athlete_id).in_("id", [r["id"] for r in rows]).execute()
    return rows


def _scheduled_day_sports(args: dict[str, Any], name: str, result: Any) -> set[tuple[str, str]]:
    """(date, sport) of the items the schedule call actually saved."""
    if not isinstance(result, dict) or result.get("error"):
        return set()
    if name == "schedule_workout":
        return {(str(args.get("date") or "")[:10], _plan_sport(args.get("sport")))}
    items = args.get("workouts") if isinstance(args.get("workouts"), list) else []
    failed = {f.get("index") for f in result.get("failed") or [] if isinstance(f, dict)}
    return {
        (str(it.get("date") or "")[:10], _plan_sport(it.get("sport")))
        for i, it in enumerate(items[: coach_tools.SCHEDULE_MANY_MAX])
        if isinstance(it, dict) and i not in failed
    }


def _restore_unreplaced(db: Any, removed: list[dict[str, Any]], saved: set[tuple[str, str]]) -> int:
    """Put back the sessions _apply_pending_clears deleted for a day whose new session wasn't
    saved (invalid date, too long, ...), so a failed reschedule never loses the old one."""
    back = [r for r in removed if (str(r.get("planned_date"))[:10], _plan_sport(r.get("sport"))) not in saved]
    if not back:
        return 0
    try:
        db.table("training_plans").insert(back).execute()
    except Exception:
        logger.exception("[coach] could not restore %s cleared sessions", len(back))
        return 0
    return len(back)


_PLAN_TALK_RE = re.compile(
    r"\b(plan|calendar|schedul\w*|session|workout|week|weeks|month|months|today|tomorrow|monday|tuesday|"
    r"wednesday|thursday|friday|saturday|sunday|missing|fix|move|swap|add|remove|delete|clear|replace|"
    r"strength|tank|cat ?[12]|cross.?train|speed|erg|ride|run|swim)\b",
    re.IGNORECASE,
)


def _calendar_before_note(db: Any, athlete_id: str, calendar: dict[str, Any], message: str) -> str | None:
    """What is already on the calendar, from the start of this week through four weeks out, so
    the model edits what is there instead of guessing (prod: 'fix this week' rebuilt it blind)."""
    if not _PLAN_TALK_RE.search(message or ""):
        return None
    try:
        today = date.fromisoformat(str(calendar.get("current_local_date"))[:10])
    except ValueError:  # expected: calendar date missing
        return None
    week_start = today - timedelta(days=(today.weekday() + 1) % 7)  # Sunday
    note = _calendar_now_note(db, athlete_id, [week_start.isoformat(), (week_start + timedelta(days=34)).isoformat()])
    if not note:
        return None
    return note.replace(
        "[CALENDAR NOW: what is actually saved for",
        "[CALENDAR BEFORE THIS MESSAGE: what is already saved for",
    ).replace(
        "after your changes", "before you change anything"
    ).replace(
        "When you tell the athlete what the plan looks like, describe only this; never mention a session or "
        "weekday that isn't listed. If it doesn't match what they asked for, fix it with tools before replying.",
        "Read this before changing anything: keep what is already right, change only what the athlete asked "
        "for, and never re-create sessions that are already here. Use list_planned_workouts for other dates.",
    )


def _unread_plan(db: Any, athlete_id: str, args: dict[str, Any]) -> dict[str, Any] | None:
    """New blocks for a session whose current ones the model hasn't read this turn: hand them
    over instead of saving, so the edit starts from what is there. None when there's no such session."""
    try:
        row, _ = resolve_editable_plan(db, athlete_id, args)
    except Exception:
        return None
    if not isinstance(row, dict) or not isinstance(row.get("structure"), list) or not row["structure"]:
        return None
    return {
        "error": "read_before_editing",
        "detail": (
            "Nothing saved yet: you hadn't read this session's blocks. Here they are. Change only what the "
            "athlete asked for, keep the rest as is, and call update_planned_workout again."
        ),
        "current": {
            k: row.get(k) for k in ("id", "planned_date", "sport", "title", "duration_min", "primary_zone", "structure")
        },
    }


def _plan_ids_written(result: Any) -> list[str]:
    """Ids of the planned sessions a calendar write returned (copy, update, schedule)."""
    if not isinstance(result, dict) or result.get("error"):
        return []
    out = [result.get("plan_id"), result.get("id")]
    if isinstance(result.get("plan"), dict):
        out.append(result["plan"].get("id"))
    return [str(x) for x in out if x]


def _read_found_data(result: Any) -> bool:
    """A read tool's result that has something in it: no error, and not an empty list."""
    if not isinstance(result, dict) or result.get("error"):
        return False
    if result.get("count") == 0:
        return False
    return not any(isinstance(result.get(k), list) and not result[k] for k in ("plans", "workouts"))


def _unnamed_copy_target(
    db: Any, athlete_id: str, args: dict[str, Any], message: str, today: date, history: list[dict]
) -> dict[str, Any] | None:
    """copy_planned_workout onto a day the athlete never named: hold it and have the model ask.
    Prod-model runs of "Same as December 4th" copied that swim onto tomorrow unasked. Allowed:
    a day named in this message or the last two athlete messages, or today when today has an
    open session of the same sport to replace (the "make today the same as the 3rd" case)."""
    try:
        target = date.fromisoformat(str(args.get("target_date") or "")[:10])
    except ValueError:
        return None  # the tool reports a bad date itself
    recent = [message] + [
        str(r.get("content") or "") for r in reversed(history or []) if r.get("role") == "user"
    ][:2]
    if any(session_reference.names_day(m, target, today) for m in recent):
        return None
    if target == today and session_reference.replaces_same_sport(db, athlete_id, args, today):
        return None
    return {
        "error": "target_day_not_named",
        "detail": (
            f"Nothing copied: the athlete didn't say which day to put it on ({target.isoformat()} was your guess). "
            "Ask them which day, then call copy_planned_workout again."
        ),
    }


def _calendar_today(calendar: dict[str, Any]) -> date | None:
    try:
        return date.fromisoformat(str(calendar.get("current_local_date"))[:10])
    except ValueError:
        return None


# Tools that read what a session contained or how it went.
_SESSION_READ_TOOLS = frozenset({
    "list_workouts", "get_workout_summary", "get_workout_streams_window", "summarize_workouts",
    "compare_workouts", "list_planned_workouts",
})
_SESSION_TALK_RE = re.compile(
    r"\b(workouts?|sessions?|intervals?|pieces?|reps?|splits?|tank|erg(?:ed)?|rides?|rode|runs?|swims?|swam|"
    r"row(?:ed|ing)?|bike|training|plan(?:ned)?)\b|\bran\b(?!\s+out)",
    re.IGNORECASE,
)
# Watts, sets or a pace: figures that belong to a particular session.
_SESSION_FIGURES_RE = re.compile(
    r"\b\d{2,4}\s?(?:w|watts)\b|\b\d{1,2}\s?[x×]\s?\d|\b\d:\d{2}(?:\.\d)?\s?(?:min\s?)?/\s?(?:km|mi|500|100)"
    r"|\b\d:\d{2}(?:\.\d)?\s+(?:avg\s+)?splits?\b|\b(?:1[0-9]{2}|2[0-2][0-9])\s?bpm\b",
    re.IGNORECASE
)
_READ_FIRST_NOTE = (
    "[SYSTEM] Your reply quotes session figures, but you did not read any session this turn. Read it now: "
    "list_planned_workouts for what was planned, list_workouts / get_workout_summary for what was done, "
    "get_workout_streams_window for how the reps went. Then answer from those results. If the data isn't there, "
    "say so; don't fill the gap from memories or general knowledge."
)


def _unread_session_figures(message: str, reply: str) -> bool:
    """The athlete talks about training and the reply quotes session figures."""
    return bool(
        "[attached document" not in (message or "").lower()
        and _SESSION_TALK_RE.search(message or "")
        and _SESSION_FIGURES_RE.search(reply or "")
    )


def _claims_plan_change(text: str) -> bool:
    # Questions aren't claims: "Which day should I put it on?" matched "I ... put".
    statements = re.sub(r"[^.!?\n]*\?", " ", text or "")
    return bool(_PLAN_CHANGE_CLAIM_RE.search(statements))


# Coach tools that change what the cached SYSTEM CONTEXT parts (training load, biometrics,
# profile) are built from: the next turn must not reuse the pre-write copy.
_CONTEXT_DATA_WRITE_TOOLS = frozenset({
    "log_workout",
    "update_workout",
    "log_biometrics",
    "update_profile",
})


def _retire_context_after_write(athlete_id: str) -> None:
    invalidate_context_cache(athlete_id)
    try:
        from app.core.body_cache import bump_body_cache_sync

        bump_body_cache_sync(athlete_id)  # the other replica's copy too
    except Exception:
        logger.debug("[coach] body_version bump after tool write failed", exc_info=True)


_MUTATING_TOOL_NAMES = frozenset({
    "import_plan",
    "copy_planned_workout",
    "schedule_workout",
    "schedule_workouts",
    "log_workout",
    "update_workout",
    "log_biometrics",
    "update_profile",
    "update_planned_workout",
    "delete_planned_workout",
    "clear_training_plans",
    "save_memory",
    "update_memory",
})


@identifier_scrub.scoped_to_athlete
def get_coach_response_agentic(
    athlete_id: str,
    message: str,
    current_tss: float = 0.0,
    db: Client | None = None,
    conversation_id: str | None = None,
    model_name: str | None = None,
    timezone_offset_min: int | None = None,
    max_tool_hops: int = 15,
    progress_callback: Callable[[dict[str, Any]], None] | None = None,
    tools_enabled: bool = True,
    user_text: str | None = None,
    has_documents: bool | None = None,
    read_only_tools: bool = False,
) -> tuple[str, list[dict[str, str]]]:
    """
    Non-streaming coach reply with manual Gemini function calling (tool loop); see
    _get_coach_response_agentic. Logs one summary line per turn.
    """
    stats: dict[str, Any] = {"hops": 0, "models": [], "fallback": None}
    t0 = time.perf_counter()
    outcome = "error"
    # Safety guard (services/safety_guard.py): scans only what the athlete typed, and adds its
    # fixed blocks to the reply whatever the model wrote.
    signals = safety_guard.detect(user_text if user_text is not None else coach_guard.athlete_typed_text(message))
    safety_guard.record_detection(signals)
    age_band = safety_guard.athlete_age_band(db, athlete_id)
    try:
        try:
            reply, sources = _get_coach_response_agentic(
                athlete_id, message, current_tss=current_tss, db=db, conversation_id=conversation_id,
                model_name=model_name, timezone_offset_min=timezone_offset_min, max_tool_hops=max_tool_hops,
                progress_callback=progress_callback, tools_enabled=tools_enabled, user_text=user_text,
                has_documents=has_documents, read_only_tools=read_only_tools, _stats=stats,
                _safety_addendum=safety_guard.system_addendum(signals, age_band),
            )
        except Exception:
            if not signals.any:
                raise
            # A crisis message still gets its resources when the model call fails. No log
            # line here: it would tie a crisis turn to the request's athlete_id.
            reply, sources = safety_guard.CRISIS_FALLBACK_LEAD, []
            outcome = "safety_fallback"
        else:
            outcome = "failure_reply" if reply in COACH_FAILURE_REPLIES else "ok"
        reply = safety_guard.finalize_reply(
            reply, signals, age_band=age_band, db=db, athlete_id=athlete_id, conversation_id=conversation_id,
        )
        return reply, sources
    finally:
        logger.info(
            "[coach] turn ms=%s hops=%s models=%s fallback=%s outcome=%s",
            round((time.perf_counter() - t0) * 1000), stats["hops"], ",".join(stats["models"]) or "-",
            stats["fallback"] or "-", outcome,
        )


def _get_coach_response_agentic(
    athlete_id: str,
    message: str,
    current_tss: float = 0.0,
    db: Client | None = None,
    conversation_id: str | None = None,
    model_name: str | None = None,
    timezone_offset_min: int | None = None,
    max_tool_hops: int = 15,
    progress_callback: Callable[[dict[str, Any]], None] | None = None,
    tools_enabled: bool = True,
    user_text: str | None = None,
    has_documents: bool | None = None,
    read_only_tools: bool = False,
    _stats: dict[str, Any] | None = None,
    _safety_addendum: str = "",
) -> tuple[str, list[dict[str, str]]]:
    """
    Non-streaming coach reply with manual Gemini function calling (tool loop).
    tools_enabled=False skips every tool: one model call, for callers that already put the
    data in the prompt (each extra tool hop is a full model round trip).
    user_text: what the athlete typed this turn. `message` can carry attached documents' text
    in front of it; destructive-tool checks only ever look at the athlete's own words.
    Defaults to the part of `message` after the documents.
    read_only_tools: offer only tools that read data (no write can be declared, so none can run).
    has_documents: whether this turn's message carries document text (callers that build it
    know). Documents replayed from earlier in the conversation always count as well.
    Returns (athlete-facing message, web search citation sources when present).
    """
    if user_text is None:
        user_text = coach_guard.athlete_typed_text(message)
    system_instruction = load_coach_instructions()
    coach_t0 = time.perf_counter()
    stats = _stats if _stats is not None else {"hops": 0, "models": [], "fallback": None}
    history: list[dict] = []
    context_offset: int | None = None
    if db:
        try:
            asyncio.get_running_loop()
        except RuntimeError:  # expected: no running loop, run the coroutine here
            context_block, history, context_offset = asyncio.run(
                _assemble_agentic_context_parts_async(
                    db,
                    athlete_id,
                    message,
                    current_tss=current_tss,
                    conversation_id=conversation_id,
                    timezone_offset_min=timezone_offset_min,
                )
            )
        else:
            raise RuntimeError(
                "get_coach_response_agentic() was called from an async context. "
                "Use get_coach_response_agentic_async() instead."
            )
        logger.info(
            "[perf] coach_context duration_ms=%s rag_skipped=%s",
            round((time.perf_counter() - coach_t0) * 1000, 1),
            should_skip_rag_for_message(message),
        )
        _coach_progress(progress_callback, "context_ready")
    else:
        context_block = (
            f"[SYSTEM CONTEXT - DO NOT SHOW TO USER]\nAthlete ID: {athlete_id}\n"
            f"Most recent workout TSS: {current_tss}\n[END CONTEXT]"
        )
    system_with_ctx = (
        f"{system_instruction}\n\n{context_block}\n\n"
        "Calendar rule: for all relative dates, including today, tomorrow, named weekdays, this week, and next week, "
        "use the athlete-local current_local_date, current_local_weekday, tomorrow_date, tomorrow_weekday, and upcoming_weekdays from SYSTEM CONTEXT. "
        "For follow-up clarifications, preserve the previously discussed workout date unless the athlete clearly changes it. "
        "Do not infer dates from UTC, server time, or model pretraining."
    ) + _safety_addendum

    if not db:
        final_prompt = f"{system_with_ctx}\n\nAthlete Message: {message}"
        effective_model = _primary_chat_model(model_name)
        gemini_quota.wait_for_slot(effective_model, max_wait_sec=15.0)
        response = client_for_chat_model(effective_model, _client).models.generate_content(
            model=effective_model,
            contents=final_prompt,
            config=types.GenerateContentConfig(
                thinking_config=types.ThinkingConfig(include_thoughts=False),
                temperature=0.35,
            ),
        )
        return (
            _extract_athlete_message_from_model_output(response),
            _extract_grounding_sources(response),
        )

    # History was loaded once in the context step; it goes to the model as `contents` only
    # (not also in the SYSTEM CONTEXT JSON, which is resent on every tool hop). The offset was
    # resolved there too, so the calendar needs no second profile lookup.
    calendar = _athlete_local_calendar(
        db, athlete_id, timezone_offset_min=timezone_offset_min if context_offset is None else context_offset
    )
    contents = _history_to_gemini_contents(history, image_parts=_image_loader(db, athlete_id))
    last_user = next((r for r in reversed(history) if r.get("role") == "user"), None)
    history_has_images = bool(last_user and last_user.get("image_urls"))
    # Always append the current user message (history alone is not sufficient).
    before = _calendar_before_note(db, athlete_id, calendar, message) if (tools_enabled and db is not None) else None
    if before:
        contents.append(types.Content(role="user", parts=[types.Part.from_text(text=before)]))
    # Past days the message names ("same as December 3rd"): what was planned, from the calendar.
    # The note above only covers this week on, so the model used to fall back on its memories.
    today = _calendar_today(calendar)
    match_day = session_reference.template_date(message, today) if (tools_enabled and today) else None
    match_changes = bool(match_day) and session_reference.wants_changes(message)
    has_reference = False
    if tools_enabled and today:
        referenced = session_reference.referenced_sessions_note(db, athlete_id, message, today)
        if referenced:
            has_reference = True
            contents.append(types.Content(role="user", parts=[types.Part.from_text(text=referenced)]))
    contents.append(types.Content(role="user", parts=[types.Part.from_text(text=_calendar_preface(message, calendar))]))
    # If there was no history, `contents` is now a 1-item list with the current message.

    # (There used to be a keyword "backstop" here that deleted a whole week of plans
    # whenever a message mentioned delete/remove/clear + plan + this/next week, before
    # the model saw it, so "don't remove anything from my plan next week" wiped it.
    # Clearing is now only ever the model's explicit, bounded clear_training_plans call.)

    # The chat runs on the self-hosted chat model. A Gemini fallback model is only added when a
    # self-hoster opted into Gemini (llm_provider.gemini_fallback_model); otherwise a failed
    # turn gets COACH_BUSY_REPLY and nothing is sent to Google.
    candidates: list[str] = _chat_candidates(model_name)
    primary_model = candidates[0]

    # Only use ThinkingConfig for models that specifically support it
    is_thinking_model = "thinking" in primary_model.lower()
    
    # The prompt tells the model to call internal_scratchpad first; when that tool is dropped
    # (native-thinking models) say so, so it doesn't try to call a tool that isn't there.
    system_for_models = system_with_ctx
    if coach_tools.scratchpad_dropped(candidates):
        system_for_models += SCRATCHPAD_UNAVAILABLE_NOTE
    if tools_enabled:
        config = types.GenerateContentConfig(
            system_instruction=system_for_models,
            tools=coach_tools.tools_for_models(candidates, read_only=read_only_tools),
            automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
            tool_config=types.ToolConfig(include_server_side_tool_invocations=True),
            temperature=0.4,
        )
    else:
        config = types.GenerateContentConfig(system_instruction=system_for_models, temperature=0.4)
    # After a "you said you changed the calendar but didn't" nudge, the next call must call a
    # function (mode ANY) instead of answering in text again. Function tools only: ANY can't
    # be combined with server-side search.
    forced_config = None
    if tools_enabled:
        fn_tools = [t for t in (config.tools or []) if getattr(t, "function_declarations", None)]
        forced_config = types.GenerateContentConfig(
            system_instruction=system_for_models,
            tools=fn_tools,
            automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
            tool_config=types.ToolConfig(function_calling_config=types.FunctionCallingConfig(mode="ANY")),
            temperature=0.4,
        )
    # After a "you answered without reading" nudge: the next call has to be a read.
    read_config = None
    if tools_enabled:
        read_decls = [
            d for t in (config.tools or []) for d in (getattr(t, "function_declarations", None) or [])
            if d.name in _SESSION_READ_TOOLS
        ]
        read_config = types.GenerateContentConfig(
            system_instruction=system_for_models,
            tools=[types.Tool(function_declarations=read_decls)],
            automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
            tool_config=types.ToolConfig(function_calling_config=types.FunctionCallingConfig(mode="ANY")),
            temperature=0.4,
        )
    force_tools_next = False
    force_read_next = False
    if is_thinking_model:
        config.thinking_config = types.ThinkingConfig(include_thoughts=False)

    last_response = None
    planned_dates_from_tools: list[str] = []
    # Tools that change data and actually ran this turn (any result, including errors).
    mutations_run: list[str] = []
    last_hop_wrote = False  # a mutating tool really ran in the last hop that called tools
    claim_nudged = False
    # Days changed this turn, and whether the model was already told they don't match match_day.
    changed_dates: list[str] = []
    changed_ids: list[str] = []  # the sessions those writes touched (a day can hold several)
    match_nudged = False
    # Whether session data is in front of the model: read by a tool (with a result), or put there
    # above. plans_read is narrower: a planned session's blocks came back from a tool this turn,
    # which is what an edit of those blocks needs (the note above shows other days, not this one).
    sessions_read = has_reference
    plans_read = False
    read_nudged = False
    # clear_training_plans the athlete didn't ask for: held until sessions are scheduled, then
    # applied only to the days that get new sessions (so a partial reschedule can't wipe a plan).
    # Only the athlete's own words count: an uploaded document saying "replace" doesn't.
    # A range clear ("clear my plan for November") runs as asked; a single-session delete
    # ("delete Tuesday's run") or a negation ("don't delete anything") isn't one.
    explicit_clear = coach_guard.explicit_range_clear(user_text)
    confirm_scope = f"{athlete_id}:{conversation_id or ''}"
    prev_coach = coach_guard.previous_coach_text(history)
    recent_athlete = coach_guard.recent_athlete_texts(history)
    # Untrusted text the model sees this turn that may hold injected requests: documents or
    # photos attached now, or replayed from earlier messages (_attachment_preface, images).
    # Also set inside the tool loop once web_search returns results (result_taints_turn).
    if has_documents is None:
        has_documents = coach_guard.ATHLETE_MESSAGE_MARKER in (message or "") and "[ATTACHED DOCUMENT:" in (message or "")
    has_documents = has_documents or any(
        r.get("role") == "user"
        and (any(isinstance(d, dict) for d in (r.get("attachments") or [])) or r.get("image_urls"))
        for r in history
    )
    pending_clears: list[tuple[str, str]] = []
    # Destructive/sensitive calls the athlete didn't ask for: held, and listed under the reply.
    pending_confirmations: list[tuple[str, str, str]] = []  # (tool, summary, ref id)
    last_tool_names: list[str] = []
    max_hops = _agentic_max_tool_hops(message, has_images=history_has_images)
    if has_reference:
        max_hops = max(max_hops, 10)  # room to copy, check and correct
    elif tools_enabled and _SESSION_TALK_RE.search(message or ""):
        # Reading a session properly (find it, summary, streams, plan) takes more than the short
        # budget; the model only uses the rounds it needs.
        max_hops = max(max_hops, 8)
    self_hosted_failed = False
    # The self-hosted chat model gets what is left of this budget (minus a Gemini reserve);
    # after that the turn continues on Gemini.
    turn_deadline = coach_t0 + float(settings.CHAT_TURN_DEADLINE_SEC) if chat_uses_openai() else None
    for _hop in range(max_hops):
        stats["hops"] = _hop + 1
        hop_t0 = time.perf_counter()
        _coach_progress(progress_callback, "thinking", hop=_hop)
        _hop_error: Exception | None = None
        hop_candidates = [m for m in candidates if not (self_hosted_failed and is_chat_openai_model(m))]
        hop_config = (
            read_config if (force_read_next and read_config is not None)
            else forced_config if (force_tools_next and forced_config is not None)
            else config
        )
        # Only functions this hop's request declared may run (not any name in TOOL_HANDLERS).
        hop_offered = coach_guard.declared_tool_names(hop_config)
        for _model_idx, effective_model in enumerate(hop_candidates):
            _hop_error = None
            _transient = False
            chat_timeout = None
            if is_chat_openai_model(effective_model):
                chat_timeout = _chat_model_timeout(turn_deadline)
                if chat_timeout is None:
                    if _model_idx < len(hop_candidates) - 1:
                        logger.warning(
                            "[coach] turn time limit: %.0fs used, rest of the turn on %s",
                            time.perf_counter() - coach_t0, hop_candidates[_model_idx + 1],
                        )
                        self_hosted_failed = True
                        stats["fallback"] = stats["fallback"] or "turn_time_limit"
                        continue
                    if not gemini_fallback_model():
                        # Local-only: the turn's time budget is spent; end it (busy reply)
                        # instead of giving the model another full request timeout.
                        _hop_error = TimeoutError("coach turn time limit reached")
                        break
                    chat_timeout = float(settings.CHAT_REQUEST_TIMEOUT_SEC)
            # Only the last candidate is retried: a failing call can itself take 10+ s, so when
            # a fallback model exists it is tried after one failure instead of after 3 retries.
            max_attempts = 3 if _model_idx == len(hop_candidates) - 1 else 1
            for _attempt in range(max_attempts):
                if _attempt and chat_timeout is not None and not gemini_fallback_model():
                    # Retries stay inside the turn's time budget too.
                    chat_timeout = _chat_model_timeout(turn_deadline)
                    if chat_timeout is None:
                        break
                call_t0 = time.perf_counter()
                try:
                    # Blocks (bounded) rather than firing and getting a 429 —
                    # the free-tier RPM budget for the Gemma models here is
                    # tight enough (~30/min) that a single multi-hop turn
                    # plus its title/memory background calls can burn
                    # through it on their own. A GeminiQuotaExceededError
                    # here contains "quota exceeded", so it flows straight
                    # into the existing _should_fallback_chat_model() check
                    # below like any other overload signal.
                    gemini_quota.wait_for_slot(effective_model, max_wait_sec=20.0)
                    call_t0 = time.perf_counter()
                    last_response = _generate(effective_model, contents, hop_config, timeout=chat_timeout)
                    _log_model_call(_hop, effective_model, call_t0, last_response)
                    stats["models"].append(effective_model)
                    _hop_error = None
                    break
                except Exception as e:
                    _log_model_call(_hop, effective_model, call_t0, error=e)
                    _hop_error = e
                    err_str = str(e)
                    # Catch broad transient errors and connection-level failures
                    is_transient = any(
                        k in err_str
                        for k in (
                            "500", "503", "INTERNAL", "overloaded", "Server disconnected",
                            "RemoteProtocolError", "EOF",
                            # Rate-limit/timeout signatures — previously excluded, so a 429
                            # or a slow tool-heavy hop skipped straight to the single-attempt
                            # failure path below instead of getting a backoff-and-retry.
                            "429", "RESOURCE_EXHAUSTED", "DEADLINE_EXCEEDED", "timeout", "Timeout",
                            # httpx.ReadTimeout's message is "The read operation timed out".
                            "timed out", "504",
                        )
                    ) or isinstance(e, (httpx.TimeoutException, TimeoutError))
                    _transient = is_transient
                    if _attempt < max_attempts - 1 and is_transient:
                        wait = 1.5 * (_attempt + 1)
                        logger.warning(
                            "[coach] transient error model=%s hop=%s attempt=%s: %s; retrying in %ss",
                            effective_model, _hop, _attempt + 1, e, wait,
                        )
                        time.sleep(wait)
                        continue
                    break

            # Success with this model.
            if _hop_error is None:
                break

            # If this model looks overloaded/unavailable (or hit any transient error), try the
            # next configured fallback model.
            # Any failure of the self-hosted chat model falls back (it has no "overloaded" codes).
            if _model_idx < len(hop_candidates) - 1 and (
                _transient
                or _should_fallback_chat_model(str(_hop_error))
                or is_chat_openai_model(effective_model)
            ):
                logger.warning(
                    "[coach] model=%s failed (hop %s), trying fallback model=%s",
                    effective_model, _hop, hop_candidates[_model_idx + 1],
                )
                stats["fallback"] = stats["fallback"] or type(_hop_error).__name__
                if is_chat_openai_model(effective_model):
                    # Stay on Gemini for the rest of this turn rather than waiting on the
                    # self-hosted model again at every tool hop.
                    logger.warning("[coach] self-hosted chat model failed, using %s for this turn: %r",
                                   hop_candidates[_model_idx + 1], _hop_error)
                    self_hosted_failed = True
                continue

            # Otherwise don't keep iterating candidates.
            break

        force_tools_next = False
        force_read_next = False
        logger.info(
            "[perf] coach_hop hop=%s duration_ms=%s",
            _hop,
            round((time.perf_counter() - hop_t0) * 1000, 1),
        )

        if _hop_error is not None:
            logger.error("[coach] generate_content failed after retries (hop %s): %r", _hop, _hop_error)
            # last_tool_names only sees model-issued function calls; the
            # backward scan also catches the deterministic pre-loop
            # backstops (e.g. clear_training_plans below) and skips past a
            # calendar-reminder turn appended after the real tool result —
            # see _tool_names_from_last_function_response's docstring.
            tool_names = _tool_names_from_last_function_response(contents) or last_tool_names
            if tool_names:
                # The call that was meant to turn tool results into a final
                # answer failed — this used to unconditionally claim "I have
                # successfully processed your data and updated your status",
                # which is actively false for a read-only question (nothing
                # was updated) and gives no signal that anything went wrong.
                # Only claim a change happened if a mutating tool actually
                # ran in the hop right before this failure.
                # Held or refused calls wrote nothing: only claim a change if one really ran.
                if last_hop_wrote and any(name in _MUTATING_TOOL_NAMES for name in tool_names):
                    return (COACH_PARTIAL_ERROR_REPLY, [])
                return (COACH_ERROR_REPLY, [])
            if not gemini_fallback_model():
                # Local provider: the model is down or overloaded. Say so plainly.
                return (COACH_BUSY_REPLY, [])
            raise _hop_error

        if not last_response.candidates:
            break
        cand = last_response.candidates[0]
        if not cand.content or not cand.content.parts:
            break

        parts = list(cand.content.parts)
        fcs = [getattr(p, "function_call", None) for p in parts if getattr(p, "function_call", None)]
        has_tool_results = any(
            getattr(p, "function_response", None) is not None for p in parts
        )

        if fcs:
            # Carry each part's thought_signature over: Gemini 3+ attaches one to the model's
            # function_call parts and rejects the follow-up request with a 400 if it is missing.
            fc_parts: list[types.Part] = [
                types.Part(
                    function_call=p.function_call,
                    thought_signature=getattr(p, "thought_signature", None),
                )
                for p in parts
                if getattr(p, "function_call", None)
            ]
            if not fc_parts:
                break
            last_tool_names = [fc.name for fc in fcs if fc is not None and fc.name]
            contents.append(types.Content(role="model", parts=fc_parts))

            fr_parts: list[types.Part] = []
            hop_dates: list[str] = []
            mutations_before = len(mutations_run)
            blocked_this_hop = False
            for fc in fcs:
                if fc is None or not fc.name:
                    continue
                name = fc.name
                _coach_progress(progress_callback, "tool", tool=name)
                args = coach_tools.parse_function_args(fc)
                # Relative days ("tomorrow") from the athlete's words, not from document text.
                args = _normalize_relative_tool_dates(name, args, message=user_text, calendar=calendar)
                handler = coach_tools.TOOL_HANDLERS.get(name)
                tool_t0 = time.perf_counter()
                # Set when the backend answers instead of the tool (nothing was written).
                held: dict[str, Any] | None = None
                # Set when the call isn't allowed at all this turn: not offered, or a
                # destructive change the athlete hasn't asked for or confirmed.
                refused: dict[str, Any] | None = None
                try:
                    if name not in hop_offered:
                        refused = coach_guard.not_offered_result(name)
                    elif name in coach_guard.GUARDED_TOOLS:
                        hold = coach_guard.confirmation_needed(
                            name, args, user_text=user_text, prev_coach=prev_coach, db=db,
                            athlete_id=athlete_id, has_documents=has_documents,
                            today=today, recent_athlete=recent_athlete, scope=confirm_scope,
                        )
                        if hold:
                            logger.info("[coach] tool %s held for the athlete's confirmation", name)
                            pending_confirmations.append((name, *hold))
                            refused = coach_guard.needs_confirmation_result(hold[0], args)
                    if refused:
                        held = refused
                    elif (
                        name == "update_planned_workout"
                        and isinstance(args.get("structure"), list)
                        and (not plans_read or blocked_this_hop)
                        # The athlete OK'd these exact blocks; re-reading first would let the
                        # model change them and need a second OK.
                        and not coach_guard.confirmed(
                            name, args, user_text=user_text, prev_coach=prev_coach, scope=confirm_scope
                        )
                    ):
                        held = _unread_plan(db, athlete_id, args)
                    elif name == "copy_planned_workout" and today and not coach_guard.confirmed(
                        name, args, user_text=user_text, prev_coach=prev_coach, scope=confirm_scope
                    ):
                        # The athlete's own words name the day, not an attached document. (A
                        # yes to the footer naming the copy already settled the day.)
                        held = _unnamed_copy_target(db, athlete_id, args, user_text, today, history)
                    if refused:
                        result = refused
                    elif held:
                        result = held
                        if name == "update_planned_workout":
                            # Every blind edit in this hop gets its blocks back, not just the first.
                            blocked_this_hop = True
                    elif name == "clear_training_plans" and not explicit_clear:
                        result = _defer_clear(args, pending_clears)
                    elif name == "import_plan":
                        result = plan_import.run_import(
                            args,
                            athlete_id=athlete_id,
                            db=db,
                            history=history,
                            current_message=message,
                            load_images=_image_loader(db, athlete_id),
                        )
                    else:
                        if name in ("schedule_workout", "schedule_workouts") and pending_clears and handler:
                            removed = _apply_pending_clears(db, athlete_id, args, name, pending_clears)
                            try:
                                result = handler(args, athlete_id, db)
                            except Exception as e:
                                logger.warning("[coach] tool %s failed", name, exc_info=True)
                                result = tool_error(e)
                            if removed:
                                _restore_unreplaced(db, removed, _scheduled_day_sports(args, name, result))
                        else:
                            result = handler(args, athlete_id, db) if handler else {"error": f"unknown_tool:{name}"}
                except Exception as e:
                    logger.warning("[coach] tool %s failed", name, exc_info=True)
                    result = tool_error(e)
                if name == "schedule_workout" and isinstance(result, dict):
                    planned_date = result.get("planned_date")
                    workout_strict = result.get("workout_strict")
                    if not isinstance(planned_date, str) and isinstance(workout_strict, dict):
                        planned_date = workout_strict.get("date")
                    if isinstance(planned_date, str) and planned_date:
                        planned_dates_from_tools.append(planned_date[:10])
                if name == "schedule_workouts" and isinstance(result, dict):
                    for item in result.get("scheduled") or []:
                        d = item.get("date") if isinstance(item, dict) else None
                        if isinstance(d, str) and d:
                            planned_dates_from_tools.append(d[:10])
                # Name, time and outcome only: arguments and results carry the athlete's data.
                logger.info(
                    "[coach] tool hop=%s name=%s ms=%s ok=%s",
                    _hop, name, round((time.perf_counter() - tool_t0) * 1000),
                    not (isinstance(result, dict) and result.get("error")),
                )
                if not has_documents and coach_guard.result_taints_turn(name, result):
                    # Third-party text (web results) is now in view for the rest of the turn:
                    # memory saves and unasked-for scheduling need the athlete's OK from here on.
                    has_documents = True
                if name in _MUTATING_TOOL_NAMES and not held:
                    mutations_run.append(name)
                    if name in _CONTEXT_DATA_WRITE_TOOLS:
                        _retire_context_after_write(athlete_id)
                if name in _SESSION_READ_TOOLS and _read_found_data(result):
                    sessions_read = True
                    if name == "list_planned_workouts":
                        plans_read = True
                if name in ("update_planned_workout", "copy_planned_workout") and _read_found_data(result):
                    plans_read = True  # the result carries the session's current blocks
                if held and not refused and name == "update_planned_workout":
                    plans_read = True  # it now has the current blocks (next hop's edit goes through)
                if name in _CALENDAR_CHANGE_TOOLS and not held:
                    hop_dates.extend(_dates_touched(args, result))
                    changed_ids.extend(_plan_ids_written(result))
                # Durations also as text ("90 min", "7h 29m") so replies never say "449 minutes".
                fr_parts.append(types.Part.from_function_response(name=name, response=with_duration_text(result)))
            last_hop_wrote = len(mutations_run) > mutations_before
            if fr_parts:
                contents.append(types.Content(role="user", parts=fr_parts))
                if hop_dates:
                    changed_dates.extend(hop_dates)
                    note = _calendar_now_note(db, athlete_id, hop_dates)
                    if note:
                        contents.append(types.Content(role="user", parts=[types.Part.from_text(text=note)]))
                reminder = _calendar_tool_result_reminder(planned_dates_from_tools, calendar)
                if reminder:
                    contents.append(types.Content(role="user", parts=[types.Part.from_text(text=reminder)]))
            continue

        if has_tool_results:
            contents.append(cand.content)
            continue

        joined = _extract_non_thought_text_from_response(last_response)
        if joined.strip():
            final_text = _extract_athlete_message_from_text(joined)
            if not _is_failed_extraction(final_text):
                # The reply says the calendar/plan was changed, but no write tool ran this turn:
                # nothing was saved. Push back once so the model makes the calls for real.
                wrote = any(n in _PLAN_WRITE_TOOLS for n in mutations_run)
                if tools_enabled and not wrote and _claims_plan_change(final_text):
                    if not claim_nudged and _hop < max_hops - 1:
                        claim_nudged = True
                        logger.warning("[coach] reply claimed a plan change without tool calls; nudging")
                        contents.append(cand.content)
                        contents.append(types.Content(role="user", parts=[types.Part.from_text(text=_UNSAVED_CLAIM_NOTE)]))
                        force_tools_next = True
                        continue
                    logger.warning("[coach] reply still claims a plan change without tool calls")
                    final_text = f"{final_text}\n\n{_UNSAVED_CLAIM_DISCLAIMER}"
                if (
                    tools_enabled
                    and not sessions_read
                    and not read_nudged
                    and not mutations_run
                    and not history_has_images
                    and _hop < max_hops - 2
                    and _unread_session_figures(message, final_text)
                ):
                    read_nudged = True
                    logger.warning("[coach] reply quotes session figures without reading a session; nudging")
                    contents.append(cand.content)
                    contents.append(types.Content(role="user", parts=[types.Part.from_text(text=_READ_FIRST_NOTE)]))
                    force_read_next = True
                    continue
                # "Same as the 3rd": compare the saved blocks with the 3rd's before saying so.
                # With changes asked for, the check is the other way round: still identical = not done.
                mismatch = (
                    session_reference.template_mismatch(
                        db, athlete_id, match_day, changed_dates, today, changes=match_changes, plan_ids=changed_ids
                    )
                    if match_day and today and changed_dates
                    else None
                )
                if mismatch:
                    if not match_nudged and _hop < max_hops - 1:
                        match_nudged = True
                        logger.warning("[coach] saved session isn't what was asked (match=%s); nudging", not match_changes)
                        contents.append(cand.content)
                        contents.append(types.Content(role="user", parts=[types.Part.from_text(text=mismatch["note"])]))
                        continue
                    logger.warning("[coach] saved session still isn't what was asked (match=%s)", not match_changes)
                    final_text = f"{final_text}\n\n{mismatch['short']}"
                final_text = _correct_relative_date_language(final_text, planned_dates_from_tools, calendar)
                final_text = coach_guard.strip_forged_footer(final_text)
                footer = coach_guard.confirmation_footer(pending_confirmations, final_text)
                if footer:
                    final_text = f"{final_text}\n\n{footer}"
                return (final_text, _extract_grounding_sources(last_response))
        break

    fallback = _extract_non_thought_text_from_response(last_response) if last_response else ""
    final = _extract_athlete_message_from_text(fallback)
    if _is_failed_extraction(final):
        final = ""
    if not final and last_response is not None and tools_enabled:
        # Ran out of tool rounds mid-task (e.g. importing a long plan). The tool results
        # are already in `contents`; ask once more with tools off so the athlete gets an
        # honest summary of what was done and what is left, not a generic failure.
        final = _wrap_up_after_tool_budget(
            contents,
            system_for_models,
            [m for m in candidates if not (self_hosted_failed and is_chat_openai_model(m))],
            turn_deadline=turn_deadline,
        )
    if (
        final
        and tools_enabled
        and not any(n in _PLAN_WRITE_TOOLS for n in mutations_run)
        and _claims_plan_change(final)
    ):
        logger.warning("[coach] fallback reply claims a plan change without tool calls")
        final = f"{final}\n\n{_UNSAVED_CLAIM_DISCLAIMER}"
    if final and match_day and today and changed_dates:
        mismatch = session_reference.template_mismatch(
            db, athlete_id, match_day, changed_dates, today, changes=match_changes, plan_ids=changed_ids
        )
        if mismatch:
            logger.warning("[coach] out of tool rounds with a session that isn't what was asked")
            final = f"{final}\n\n{mismatch['short']}"
    final = _correct_relative_date_language(final, planned_dates_from_tools, calendar)
    final = coach_guard.strip_forged_footer(final)
    footer = coach_guard.confirmation_footer(pending_confirmations, final)
    if final and footer:
        final = f"{final}\n\n{footer}"
    grounding = _extract_grounding_sources(last_response) if last_response else []
    if not final and last_response is not None:
        part_kinds = []
        try:
            cand = (last_response.candidates or [None])[0]
            for p in getattr(getattr(cand, "content", None), "parts", None) or []:
                if getattr(p, "function_call", None):
                    part_kinds.append("function_call")
                elif getattr(p, "function_response", None):
                    part_kinds.append("function_response")
                elif getattr(p, "thought", False):
                    part_kinds.append("thought")
                elif getattr(p, "text", None):
                    part_kinds.append("text")
                else:
                    part_kinds.append(type(p).__name__)
        except Exception:  # expected: diagnostic only, part shapes vary by SDK
            part_kinds = ["unknown"]
        logger.warning(
            "[coach] empty athlete reply after %s hop(s); part_kinds=%s",
            _hop + 1 if last_response else 0,
            part_kinds,
        )
    return (final or COACH_INCOMPLETE_REPLY, grounding)


async def get_coach_response_agentic_async(
    athlete_id: str,
    message: str,
    current_tss: float = 0.0,
    db: Client | None = None,
    conversation_id: str | None = None,
    model_name: str | None = None,
    timezone_offset_min: int | None = None,
    max_tool_hops: int = 15,
    user_text: str | None = None,
    has_documents: bool | None = None,
    read_only_tools: bool = False,
) -> tuple[str, list[dict[str, str]]]:
    """
    Async-safe wrapper for use from `async def` code.

    The Gemini SDK calls (and the agentic tool-loop) are synchronous; this helper runs
    the full agentic implementation in a worker thread so it retains tool calling,
    retries/fallbacks, and max_tool_hops behavior.
    """
    return await asyncio.to_thread(
        get_coach_response_agentic,
        athlete_id=athlete_id,
        message=message,
        current_tss=current_tss,
        db=db,
        conversation_id=conversation_id,
        model_name=model_name,
        timezone_offset_min=timezone_offset_min,
        max_tool_hops=max_tool_hops,
        user_text=user_text,
        has_documents=has_documents,
        read_only_tools=read_only_tools,
    )


_BULK_PLAN_HINTS = (
    "[attached document",
    "training plan",
    "full plan",
    "whole plan",
    "into the plan",
    "into my plan",
    "into the app",
    "import",
    "weeks",
    "months",
    "month",
    "photo",
    "picture",
    "screenshot",
)


def _agentic_max_tool_hops(message: str, has_images: bool = False) -> int:
    msg_l = (message or "").lower()
    # Importing or building a multi-week plan: clear + several batches + checks.
    if has_images or any(h in msg_l for h in _BULK_PLAN_HINTS):
        return 14
    if any(
        w in msg_l
        for w in (
            "schedule",
            "plan my",
            "build my",
            "clear my",
            "delete my",
            "this week",
            "next week",
            "training week",
        )
    ):
        return 8
    if should_skip_rag_for_message(message):
        return 3
    return 5


async def _assemble_agentic_context_async(
    db: Client,
    athlete_id: str,
    message: str,
    current_tss: float = 0.0,
    conversation_id: str | None = None,
    timezone_offset_min: int | None = None,
) -> str:
    """The SYSTEM CONTEXT block for the agentic coach (see _assemble_agentic_context_parts_async)."""
    context_block, _, _ = await _assemble_agentic_context_parts_async(
        db,
        athlete_id,
        message,
        current_tss=current_tss,
        conversation_id=conversation_id,
        timezone_offset_min=timezone_offset_min,
    )
    return context_block


async def _assemble_agentic_context_parts_async(
    db: Client,
    athlete_id: str,
    message: str,
    current_tss: float = 0.0,
    conversation_id: str | None = None,
    timezone_offset_min: int | None = None,
) -> tuple[str, list[dict], int]:
    """Parallel DB reads + optional RAG for agentic coach.

    Returns (SYSTEM CONTEXT block, conversation history, resolved timezone offset). The
    history is returned for the caller to send as model `contents`; the context block only
    names the conversation, so the messages are not sent twice on every tool hop.
    """
    use_rag = not should_skip_rag_for_message(message)

    async def load_memories() -> list[dict]:
        if not use_rag:
            return []
        return await asyncio.to_thread(
            retrieve_relevant_memories, athlete_id, message, db, 5
        )

    async def load_hist() -> list[dict]:
        if not conversation_id:
            return []
        return await asyncio.to_thread(
            _load_conversation_history, db, athlete_id, conversation_id, 24
        )

    # Read fresh each turn, not through _context_parts_cache: not every write path (strain
    # refresh, TSS recalculation, device syncs) retires that cache, and the coach must see
    # what was just written.
    training, bio, profile, memories, hist_rows = await asyncio.gather(
        asyncio.to_thread(_summarize_training_load, db, athlete_id, current_tss),
        asyncio.to_thread(_summarize_biometrics, db, athlete_id),
        asyncio.to_thread(_summarize_athlete_profile, db, athlete_id),
        load_memories(),
        load_hist(),
    )
    offset = coerce_timezone_offset_min(
        profile.get("timezone_offset_min") if timezone_offset_min is None else timezone_offset_min
    )
    calendar = _calendar_context_for_offset(offset)
    today = calendar["current_local_date"]
    profile = {**profile, "timezone_offset_min": offset}
    ctx: dict = {
        "date": today,
        **calendar,
        "timezone_offset_min": offset,
        "calendar_rules": {
            "today": "Resolve today from current_local_date in the athlete's timezone.",
            "tomorrow": "Resolve tomorrow from tomorrow_date in the athlete's timezone.",
            "named_weekdays": "Resolve weekday names from upcoming_weekdays.",
            "followups": "If the athlete clarifies a plan with words like this, that, it, or all, keep the previously discussed workout date unless they clearly change it.",
            "memory_dates": MEMORY_CONTEXT_RULE,
        },
        "athlete_id": athlete_id,
        "training_load": training,
        "biometrics": bio,
        "athlete_profile": profile,
    }
    if conversation_id:
        # The messages themselves go to the model as `contents`; keep only what those lack
        # (when each was sent, and a history load failure) so they are not sent twice.
        conversation: dict[str, Any] = {"id": conversation_id}
        # Same rows, same order as the `contents` _history_to_gemini_contents builds.
        timeline = [
            {"role": hist_rows[idx].get("role"), "created_at": hist_rows[idx].get("created_at")}
            for idx, _role, _text in _history_rows_for_model(hist_rows)
        ]
        if timeline:
            conversation["message_times"] = timeline
        errors = [r.get("content") for r in hist_rows if r.get("role") == "system"]
        if errors:
            conversation["history_errors"] = errors
        ctx["conversation"] = conversation
    context_block = (
        "[SYSTEM CONTEXT - DO NOT SHOW TO USER]\n"
        + json.dumps(with_duration_text(ctx), ensure_ascii=False)
        + "\n[END CONTEXT]"
        + memory_data_block(memories, today)
    )
    return context_block, hist_rows, offset


async def _build_system_context_string_async(
    db: Client,
    athlete_id: str,
    current_tss: float = 0.0,
    conversation_id: str | None = None,
    query: str | None = None,
    timezone_offset_min: int | None = None,
) -> str:
    """
    Same payload as _build_system_context, but DB reads run in parallel to cut
    time-to-first-token on /v1/coach/stream (four sequential round-trips → one wait).
    """
    async def load_hist() -> list[dict]:
        if not conversation_id:
            return []
        return await asyncio.to_thread(
            _load_conversation_history, db, athlete_id, conversation_id, 24
        )

    async def load_memories() -> list[dict]:
        if not query:
            return []
        return await asyncio.to_thread(retrieve_relevant_memories, athlete_id, query, db, 5)

    async def load_recent_workouts() -> list[dict]:
        return await asyncio.to_thread(recent_workouts_teaser, db, athlete_id, 2)

    training, bio, profile, hist_rows, memories, recent_workouts = await asyncio.gather(
        asyncio.to_thread(_summarize_training_load, db, athlete_id, current_tss),
        asyncio.to_thread(_summarize_biometrics, db, athlete_id),
        asyncio.to_thread(_summarize_athlete_profile, db, athlete_id),
        load_hist(),
        load_memories(),
        load_recent_workouts(),
    )
    offset = coerce_timezone_offset_min(
        profile.get("timezone_offset_min") if timezone_offset_min is None else timezone_offset_min
    )
    calendar = _calendar_context_for_offset(offset)
    today = calendar["current_local_date"]
    profile = {**profile, "timezone_offset_min": offset}
    ctx: dict = {
        "date": today,
        **calendar,
        "timezone_offset_min": offset,
        "calendar_rules": {
            "today": "Resolve today from current_local_date in the athlete's timezone.",
            "tomorrow": "Resolve tomorrow from tomorrow_date in the athlete's timezone.",
            "named_weekdays": "Resolve weekday names from upcoming_weekdays.",
            "followups": "If the athlete clarifies a plan with words like this, that, it, or all, keep the previously discussed workout date unless they clearly change it.",
            "memory_dates": MEMORY_CONTEXT_RULE,
        },
        "athlete_id": athlete_id,
        "training_load": training,
        "biometrics": bio,
        "athlete_profile": profile,
    }
    if conversation_id:
        ctx["conversation"] = {
            "id": conversation_id,
            "recent_messages": hist_rows,
        }
    if recent_workouts:
        ctx["recent_workouts"] = recent_workouts
    return (
        "[SYSTEM CONTEXT - DO NOT SHOW TO USER]\n" + json.dumps(with_duration_text(ctx), ensure_ascii=False)
        + "\n[END CONTEXT]" + memory_data_block(memories, today)
    )


def get_coach_response(
    athlete_id: str,
    message: str,
    current_tss: float = 0.0,
    db: Client | None = None,
    conversation_id: str | None = None,
    model_name: str | None = None,
    timezone_offset_min: int | None = None,
    progress_callback: Callable[[dict[str, Any]], None] | None = None,
    tools_enabled: bool = True,
    user_text: str | None = None,
    has_documents: bool | None = None,
    read_only_tools: bool = False,
) -> tuple[str, list[dict[str, str]]]:
    return get_coach_response_agentic(
        athlete_id=athlete_id,
        message=message,
        current_tss=current_tss,
        db=db,
        conversation_id=conversation_id,
        model_name=model_name,
        timezone_offset_min=timezone_offset_min,
        progress_callback=progress_callback,
        tools_enabled=tools_enabled,
        user_text=user_text,
        has_documents=has_documents,
        read_only_tools=read_only_tools,
    )

async def get_coach_response_stream(
    athlete_id: str,
    message: str,
    current_tss: float = 0.0,
    db: Client | None = None,
    conversation_id: str | None = None,
    model_name: str | None = None,
    timezone_offset_min: int | None = None,
):
    system_instruction = load_coach_instructions()
    if db:
        context_block = await _build_system_context_string_async(
            db,
            athlete_id,
            current_tss=current_tss,
            conversation_id=conversation_id,
            timezone_offset_min=timezone_offset_min,
        )
    else:
        context_block = (
            f"[SYSTEM CONTEXT - DO NOT SHOW TO USER]\nAthlete ID: {athlete_id}\nMost recent workout TSS: {current_tss}\n[END CONTEXT]"
        )
    final_prompt = (
        f"{system_instruction}\n\n{context_block}\n\n"
        "Calendar rule: for all relative dates, including today, tomorrow, named weekdays, this week, and next week, "
        "use the athlete-local current_local_date, current_local_weekday, tomorrow_date, tomorrow_weekday, and upcoming_weekdays from SYSTEM CONTEXT. "
        "For follow-up clarifications, preserve the previously discussed workout date unless the athlete clearly changes it. "
        "Do not infer dates from UTC, server time, or model pretraining.\n\n"
        f"Athlete Message: {message}"
    )
    effective_model = _primary_chat_model(model_name)
    is_thinking_model = "thinking" in effective_model.lower()
    
    config = types.GenerateContentConfig(
        temperature=0.35,
    )
    if is_thinking_model:
        config.thinking_config = types.ThinkingConfig(include_thoughts=False)

    collected: list[str] = []
    with identifier_scrub.for_athlete(athlete_id):  # no yield inside: the scope stays in this context
        for chunk in client_for_chat_model(effective_model, _client).models.generate_content_stream(
            model=effective_model,
            contents=final_prompt,
            config=config,
        ):
            t = _extract_non_thought_text_from_response(chunk, allow_text_fallback=False)
            if t:
                collected.append(t)
    full_text = "".join(collected)
    athlete_msg = _extract_athlete_message_from_text(full_text)
    if athlete_msg:
        chunk_size = 600
        for i in range(0, len(athlete_msg), chunk_size):
            yield athlete_msg[i : i + chunk_size]


_TITLE_SYSTEM = """You label coaching chat threads for a mobile sidebar.
Output exactly one short title: maximum 8 words, no quotation marks, no trailing punctuation, no emojis.
Describe the concrete training topic (race, CTL/TSB, recovery, intervals, nutrition, etc.), not meta phrases like "Chat" or "Discussion"."""


def _format_transcript_for_title(rows: list[dict], max_turns: int = 16, max_chars: int = 520) -> str:
    lines: list[str] = []
    for r in rows[-max_turns:]:
        role = (r.get("role") or "").strip()
        content = (r.get("content") or "").strip()
        content = re.sub(r"\s+", " ", content)
        if len(content) > max_chars:
            content = content[: max_chars - 1] + "…"
        label = "Athlete" if role == "user" else "Coach"
        if content:
            lines.append(f"{label}: {content}")
    return "\n".join(lines)


def _sanitize_generated_title(raw: str) -> str:
    t = (raw or "").strip().splitlines()[0] if (raw or "").strip() else ""
    t = t.strip(" \t\"'“”`•-—:")
    t = re.sub(r"^title:\s*", "", t, flags=re.I)
    t = re.sub(r"\s+", " ", t).strip()
    if len(t) > 72:
        t = t[:72].rsplit(" ", 1)[0] if " " in t[:72] else t[:72]
    return t[:60]


def _fallback_title_from_history(rows: list[dict]) -> str:
    for r in reversed(rows):
        if (r.get("role") or "").strip() != "user":
            continue
        content = (r.get("content") or "").strip()
        if not content:
            continue
        base = " ".join(content.replace("\n", " ").split())
        words = base.split(" ")
        title = " ".join(words[:8])
        if len(words) > 8:
            title += "…"
        return title[:60]
    return "New chat"


@identifier_scrub.scoped_to_athlete
def generate_coach_conversation_title(
    db: Client,
    athlete_id: str,
    conversation_id: str,
    model_name: str | None = None,
) -> str:
    """
    Builds a short sidebar title from recent coach/athlete messages (sync; call via asyncio.to_thread from async routes).
    """
    rows = _load_conversation_history(db, athlete_id, conversation_id, limit=24)
    transcript = _format_transcript_for_title(rows)
    if not transcript.strip():
        return "New chat"

    effective_model = resolve_model(model_name, settings.GEMINI_MODEL)
    prompt = f"{_TITLE_SYSTEM}\n\n---\n{transcript}\n---\nTitle:"
    try:
        # Best-effort background work competing with the chat model's own
        # RPM budget right after a reply — a short wait here means a busy
        # budget just falls back to the heuristic title below instead of
        # eating into the budget the actual chat reply needs.
        gemini_quota.wait_for_slot(effective_model, max_wait_sec=5.0)
        response = _client.models.generate_content(
            model=effective_model,
            contents=prompt,
            config=types.GenerateContentConfig(max_output_tokens=48, temperature=0.25),
        )
        text = (getattr(response, "text", None) or "").strip()
        title = _sanitize_generated_title(text)
        if len(title) < 4:
            return _fallback_title_from_history(rows)
        return title
    except Exception:
        logger.warning("[coach] title generation failed; using fallback title", exc_info=True)
        return _fallback_title_from_history(rows)