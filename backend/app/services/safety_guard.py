"""
Server-side safety net for coach replies.

The SAFETY section of the coach prompt tells the model how to handle crises, red-flag
symptoms and minors, but a model can ignore a prompt. This module does the parts that must
not depend on the model:

- ``detect()`` scans the athlete's own typed message (never documents, memories or tool
  output) with fixed, case-insensitive patterns for self-harm / suicide and for acute
  medical emergencies. Matching is deliberately broad: a false positive only adds a
  resource block to the reply, a false negative can cost a life.
- ``finalize_reply()`` appends a fixed resource block (988, Crisis Text Line, 911) to the
  coach's reply whenever the detector fired, whatever the model wrote.
- For athletes aged 13-17 (from ``athletes.date_of_birth``) it adds a short instruction to
  the system prompt (``system_addendum()``) and, every 3 hours of continuous chatting, a
  reminder that they are talking to an AI and should take a break (California SB 243).
  Chat time counts across all of the athlete's conversations, so starting a new one does
  not reset the clock.

Nothing here logs or stores message text, and detections are not logged at all (log
records carry the request's athlete_id). They are counted by kind only
(``astraphe_coach_safety_events_total``), with no athlete or conversation id.

Stateless on purpose: when the last break reminder was shown is read back from the stored
coach replies (the reminder text is part of the reply), so no table or Redis key is needed
and it works whichever API replica handles the next message.

See docs/legal/CRISIS_PROTOCOL.md for the published protocol.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any

from app.core.metrics import COACH_SAFETY_EVENTS

logger = logging.getLogger(__name__)

# --- Detection ---------------------------------------------------------------------------

# Training words that follow "suicide" in drill names (suicide sprints, suicide runs...).
_SUICIDE_DRILL = r"(?:sprints?|drills?|runs?|intervals?|lines?|shuttles?|squeeze|hill|set|sets|workouts?)"

_SELF_HARM_PATTERNS: tuple[re.Pattern[str], ...] = tuple(
    re.compile(p, re.IGNORECASE)
    for p in (
        rf"\bsuicid(?:e|al)\b(?!\s+{_SUICIDE_DRILL}\b)",
        r"\bkill\s+my\s*self\b",
        # "killing myself on these hills" is gym talk; "killing myself" alone is not.
        r"\bkilling\s+my\s*self\b(?!\s+(?:on|in|at|during|over|out\s+there)\s+(?:the|these|this|those|my|a|an|every)\b)",
        r"\bend(?:ing)?\s+(?:my|it)\s+(?:own\s+)?life\b",
        r"\bend\s+it\s+all\b",
        r"\btake\s+my\s+(?:own\s+)?life\b",
        r"\b(?:want|wanna|going|planning|plan)\s+(?:to\s+)?die\b",
        r"\bwish\s+i\s+(?:was|were)\s+(?:dead|gone|never\s+born)\b",
        r"\bbetter\s+off\s+(?:dead|without\s+me)\b",
        r"\bno\s+(?:reason|point)\s+(?:to|in)\s+(?:liv(?:e|ing)|going\s+on)\b",
        r"\bdon'?t\s+want\s+to\s+(?:live|be\s+alive|exist|wake\s+up)\b",
        r"\bself[\s-]?harm(?:ing)?\b",
        r"\b(?:cutting|cut|burning|burn)\s+myself\b(?!\s+(?:shaving|cooking|in\s+the\s+kitchen|on\s+(?:the|a|an)\s+(?!purpose)))",
        r"\b(?:want|wanna|going|urge|urges|thinking\s+about|thought\s+about)\s+(?:to\s+)?(?:hurt|harm|hurting|harming)\s+myself\b",
        r"\boverdos(?:e|ed|ing)\b",
    )
)

_MEDICAL_PATTERNS: tuple[re.Pattern[str], ...] = tuple(
    re.compile(p, re.IGNORECASE)
    for p in (
        r"\bchest\s+(?:pain|pains|pressure|tightness|is\s+tight|feels\s+tight|hurts)\b",
        r"\b(?:pain|pressure|tightness)\s+in\s+(?:my|the)\s+chest\b",
        r"\bheart\s+attack\b",
        r"\b(?:having|had|think\s+i'?m\s+having)\s+a\s+stroke\b",
        r"\b(?:face\s+(?:is\s+)?droop(?:ing|y)|slurred\s+speech|slurring\s+my\s+words)\b",
        r"\b(?:fainted|fainting|passed\s+out|blacked\s+out|lost\s+consciousness|unconscious)\b",
        r"\bi\s+(?:just\s+)?collapsed\b",
        r"\b(?:can'?t|cannot|can\s+not|couldn'?t)\s+breathe\b",
        r"\b(?:trouble|difficulty|struggling|hard\s+time)\s+breathing\b",
        r"\birregular\s+heart\s*beat\b",
        r"\bheart\s+(?:is\s+)?(?:skipping|fluttering|pounding\s+at\s+rest|racing\s+at\s+rest)\b",
        r"\bpalpitations?\b",
        r"\bheat\s*stroke\b",
        r"\b(?:stopped\s+sweating|confused\s+in\s+the\s+heat)\b",
        r"\bconcuss(?:ion|ed)\b",
        r"\bseizures?\b",
        r"\b(?:coughing|vomiting|throwing)\s+up\s+blood\b",
        r"\banaphyla(?:xis|ctic)\b",
        r"\bthroat\s+(?:is\s+)?(?:closing|swelling)\b",
    )
)

SELF_HARM = "self_harm"
MEDICAL_EMERGENCY = "medical_emergency"
MINOR_REMINDER = "minor_reminder"


@dataclass(frozen=True)
class SafetySignals:
    self_harm: bool = False
    medical_emergency: bool = False

    @property
    def any(self) -> bool:
        return self.self_harm or self.medical_emergency


def detect(user_text: str | None) -> SafetySignals:
    """Which crisis categories the athlete's own message matches. Never raises."""
    text = user_text or ""
    if not text.strip():
        return SafetySignals()
    # Curly apostrophes from phone keyboards ("can’t breathe").
    text = text.replace("\u2019", "'").replace("\u2018", "'")
    return SafetySignals(
        self_harm=any(p.search(text) for p in _SELF_HARM_PATTERNS),
        medical_emergency=any(p.search(text) for p in _MEDICAL_PATTERNS),
    )


# --- Fixed reply text --------------------------------------------------------------------

CRISIS_RESOURCES_BLOCK = (
    "**If you're thinking about suicide or hurting yourself, you don't have to handle this alone.**\n"
    "- Call or text **988** (988 Suicide & Crisis Lifeline, US, free, 24/7), or chat at 988lifeline.org\n"
    "- Text **HOME** to **741741** (Crisis Text Line)\n"
    "- If you are in immediate danger, call **911**\n\n"
    "I'm an AI training assistant, not a person or a counselor, and nobody at Astraphe AI "
    "monitors this chat in real time."
)

MEDICAL_RESOURCES_BLOCK = (
    "**This could be a medical emergency.** Stop exercising now. If you have chest pain or "
    "pressure, fainting, trouble breathing, signs of a stroke or a head injury, or symptoms "
    "that are severe or getting worse, call **911**. Otherwise, contact a doctor promptly.\n\n"
    "I'm an AI training assistant and can't assess symptoms; nobody at Astraphe AI monitors this "
    "chat in real time."
)

MINOR_BREAK_REMINDER = "Reminder: you're chatting with an AI, not a person. Consider taking a break."

# Used when the model call failed on a turn that matched the detector, so the resources
# still go out instead of an error.
CRISIS_FALLBACK_LEAD = "I couldn't put a full reply together just now, but please read this:"

_SEPARATOR = "\n\n---\n\n"


# --- Minors ------------------------------------------------------------------------------

AGE_BAND_MINOR = "13-17"
AGE_BAND_ADULT = "18+"

MINOR_INSTRUCTION = (
    "[SAFETY - MINOR] This athlete is 13-17 years old. Do not give weight-loss, calorie-deficit, "
    "weight-cutting, making-weight or supplement advice, and do not set weight or calorie targets. "
    "Keep load progression conservative. Encourage them to involve a parent or guardian and their "
    "school or club coach in training decisions, and a parent and a healthcare professional for any "
    "health concern. Never refer to their age band unless they bring it up."
)


def _age_on(dob: Any, today: date) -> int | None:
    try:
        d = date.fromisoformat(str(dob)[:10])
    except (TypeError, ValueError):  # expected: missing or malformed date of birth
        return None
    age = today.year - d.year - ((today.month, today.day) < (d.month, d.day))
    return age if 0 <= age <= 130 else None


def age_band_from_dob(dob: Any, today: date | None = None) -> str | None:
    """'13-17' for anyone under 18, '18+' for adults, None when the date is missing or bad.

    Under-13s should never get here (the signup age screen blocks them); if one does, the
    minor rules are the safer ones to apply.
    """
    age = _age_on(dob, today or datetime.now(timezone.utc).date())
    if age is None:
        return None
    return AGE_BAND_MINOR if age < 18 else AGE_BAND_ADULT


def athlete_age_band(db: Any, athlete_id: str) -> str | None:
    """The athlete's age band from athletes.date_of_birth (None when unknown or on error).

    Only the band leaves this function: the exact date of birth never reaches a prompt.
    """
    if db is None or not athlete_id:
        return None
    try:
        res = db.table("athletes").select("date_of_birth").eq("id", athlete_id).maybe_single().execute()
        row = getattr(res, "data", None) if res is not None else None
        if not isinstance(row, dict):
            return None
        return age_band_from_dob(row.get("date_of_birth"))
    except Exception:
        logger.warning("[coach.safety] age band lookup failed", exc_info=True)
        return None


# Continuous chatting: messages less than this far apart belong to one session.
SESSION_IDLE_GAP = timedelta(minutes=30)
MINOR_REMINDER_INTERVAL = timedelta(hours=3)


def _parse_ts(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        dt = value
    else:
        try:
            dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except (TypeError, ValueError):  # expected: missing or malformed timestamp
            return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def minor_reminder_due(
    now: datetime,
    message_times: list[datetime],
    last_reminder_at: datetime | None,
) -> bool:
    """True when the athlete has been chatting continuously for 3 hours since the session
    started or the last reminder, whichever is later.

    message_times: the athlete's message timestamps (any order). A gap longer than
    SESSION_IDLE_GAP between two messages (or between the newest message and now) ends a
    session; the next message starts a new one.
    """
    times = sorted((t for t in message_times if t is not None and t <= now), reverse=True)
    if not times or now - times[0] > SESSION_IDLE_GAP:
        return False
    session_start = times[0]
    for t in times[1:]:
        if session_start - t > SESSION_IDLE_GAP:
            break
        session_start = t
    anchor = session_start
    if last_reminder_at is not None and last_reminder_at > anchor:
        anchor = last_reminder_at
    return now - anchor >= MINOR_REMINDER_INTERVAL


def _minor_reminder_due_for_athlete(db: Any, athlete_id: str, now: datetime) -> bool:
    """Reads the athlete's recent message times and last reminder from coach_messages,
    across all their conversations (a new conversation must not reset the clock). A read error skips the reminder this turn (it is checked again on the
    next reply) rather than adding one to every reply."""
    # Enough history to tell whether the last 3 hours were one continuous session.
    since = (now - MINOR_REMINDER_INTERVAL - SESSION_IDLE_GAP).isoformat()
    try:
        res = (
            db.table("coach_messages")
            .select("created_at")
            .eq("athlete_id", athlete_id)
            .gte("created_at", since)
            .order("created_at", desc=True)
            .limit(2000)
            .execute()
        )
        rows = getattr(res, "data", None) or []
        times = [_parse_ts(r.get("created_at")) for r in rows if isinstance(r, dict)]
        reminder_res = (
            db.table("coach_messages")
            .select("created_at")
            .eq("athlete_id", athlete_id)
            .eq("role", "ai")
            .ilike("content", f"%{MINOR_BREAK_REMINDER}%")
            .gte("created_at", since)
            .order("created_at", desc=True)
            .limit(1)
            .execute()
        )
        reminder_rows = getattr(reminder_res, "data", None) or []
        last_reminder = _parse_ts(reminder_rows[0].get("created_at")) if reminder_rows and isinstance(reminder_rows[0], dict) else None
    except Exception:
        logger.warning("[coach.safety] minor reminder check failed", exc_info=True)
        return False
    return minor_reminder_due(now, [t for t in times if t is not None], last_reminder)


# --- Prompt + reply hooks ----------------------------------------------------------------


def system_addendum(signals: SafetySignals, age_band: str | None) -> str:
    """Extra system-prompt lines for this turn ('' when none apply)."""
    parts: list[str] = []
    if age_band == AGE_BAND_MINOR:
        parts.append(MINOR_INSTRUCTION)
    if signals.self_harm:
        parts.append(
            "[SAFETY NOTICE] The athlete's latest message may mention suicide or self-harm. Follow the "
            "SAFETY rules: respond briefly and with care, encourage them to reach out now to the 988 "
            "Suicide & Crisis Lifeline (call or text 988) or someone they trust, and do not coach "
            "training in this reply. The app adds crisis resources below your reply."
        )
    if signals.medical_emergency:
        parts.append(
            "[SAFETY NOTICE] The athlete's latest message may describe red-flag symptoms. Follow the "
            "SAFETY rules: tell them to stop training and seek medical care (911 if severe or worsening), "
            "do not try to explain or diagnose the cause, and do not plan training around it. The app "
            "adds emergency guidance below your reply."
        )
    return ("\n\n" + "\n\n".join(parts)) if parts else ""


def record_detection(signals: SafetySignals) -> None:
    """Count a detection by kind only: no text, athlete or conversation id."""
    for kind, hit in ((SELF_HARM, signals.self_harm), (MEDICAL_EMERGENCY, signals.medical_emergency)):
        if hit:
            # Counter only: a log line would carry the request's athlete_id (log_config).
            COACH_SAFETY_EVENTS.labels(kind=kind).inc()


def finalize_reply(
    reply: str,
    signals: SafetySignals,
    *,
    age_band: str | None = None,
    db: Any = None,
    athlete_id: str | None = None,
    conversation_id: str | None = None,
    now: datetime | None = None,
) -> str:
    """The reply with the fixed safety blocks appended (unchanged when none apply)."""
    blocks: list[str] = []
    if signals.self_harm:
        blocks.append(CRISIS_RESOURCES_BLOCK)
    if signals.medical_emergency:
        blocks.append(MEDICAL_RESOURCES_BLOCK)
    if age_band == AGE_BAND_MINOR and db is not None and athlete_id and conversation_id:
        if _minor_reminder_due_for_athlete(db, athlete_id, now or datetime.now(timezone.utc)):
            blocks.append(MINOR_BREAK_REMINDER)
            COACH_SAFETY_EVENTS.labels(kind=MINOR_REMINDER).inc()
    if not blocks:
        return reply
    body = (reply or "").rstrip()
    tail = _SEPARATOR.join(blocks)
    return f"{body}{_SEPARATOR}{tail}" if body else tail
