"""Timed notifications: morning readiness (once last night's sleep is recorded), evening debrief digest (and debriefs held back by
quiet hours), weekly summary, sync problems.

`notification_loop` ticks every few minutes in every API replica; a short Redis lease lets
only one replica run a given tick (without Redis every replica ticks, as before). Each send
is claimed in notification_log first (athlete, kind, key), so replicas and restarts never
double-send. A tick reads what it needs for a chunk of athletes in a few batched queries
(today's claims, held debriefs, biometrics, sync sources) and decides per athlete in Python.
Due-time checks use the athlete's local time (athletes.timezone_offset_min) and a window
after the chosen time, so a tick that lands a few minutes late still sends.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import socket
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable, Optional

from app.core.executors import run_long_blocking, run_llm_blocking
from app.core.log_config import log_context
from app.core.metrics import loop_iteration
from app.core.perf_log import perf_span
from app.services import coach_notifications as cn
from app.services import notification_prefs as np
from app.services import tiers
from app.services.time_utils import coerce_timezone_offset_min, format_duration_min, local_datetime_from_timezone_offset

logger = logging.getLogger(__name__)

TICK_SECONDS = 300
WINDOW_MIN = 60
# Weekly notes are claimed only outside quiet hours, so their window is wider: quiet hours
# ending a little after 07:00 (or an 18:00 send with quiet hours starting soon after)
# still leave non-quiet ticks to send in.
LATE_WINDOW_MIN = 180
# Debriefs held for the 19:00 digest: everything since the previous day's window (a 20:30
# workout misses today's 19:00 window and goes out tomorrow).
HELD_LOOKBACK_HOURS = 36
# Morning readiness goes out at the first tick that finds last night's sleep recorded (and
# outside quiet hours), between these local times. Sleep that syncs in the afternoon gets no
# push; a late nap or a hand-logged night in the evening never counts as the morning one.
READY_FROM = "04:00"
READY_UNTIL = "12:00"
STALE_HOURS = 48
# Sync-problem alerts for one outage (since the last data arrived): at most this many,
# 3 days apart, then 6 days.
SYNC_MAX_ALERTS = 3
SYNC_FIRST_GAP_DAYS = 3
# Composing a weekly note with the LLM: at most this many tries per notification.
COMPOSE_MAX_ATTEMPTS = 2
PAGE_SIZE = 1000
# Athletes per batch. Each batched read sends the chunk's UUIDs in the URL (39 B each,
# commas encoded), and the Supabase gateway (Kong/Nginx) rejects request lines over 8 KiB:
# 100 keeps the longest read (a notification_log page 2) near 4 KiB.
ID_CHUNK = 100
# One replica runs each tick: the first to set this key (per APP_ENV, so deployments that
# share a Redis don't block each other); it expires a little before the next tick is due, so
# the replica that held it (or any other) can take the next one. The holder renews it after
# each chunk, so a long tick (weekly notes call the LLM) keeps it; a failed tick releases it.
# One athlete taking longer than the TTL can still let another replica start a tick: the
# notification_log claims keep that from sending anything twice.
TICK_LEASE_KEY = "notify:tick-lease"
TICK_LEASE_SECONDS = TICK_SECONDS - 30
# Compare-and-delete / compare-and-expire: only the attempt that took the lease touches it.
_LEASE_RELEASE_LUA = "if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('del', KEYS[1]) else return 0 end"
_LEASE_RENEW_LUA = (
    "if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('expire', KEYS[1], ARGV[2]) else return 0 end"
)
_UNSET: Any = object()  # "not read by the tick": the function reads it itself


# --- timing helpers (pure) ---------------------------------------------------------------

def _minutes(hhmm: str) -> int:
    h, m = hhmm.split(":")
    return int(h) * 60 + int(m)


def in_window(local_now: datetime, at: str, window_min: int = WINDOW_MIN) -> bool:
    """local_now is within [at, at + window) on its own day."""
    now_m = local_now.hour * 60 + local_now.minute
    start = _minutes(at)
    return start <= now_m < start + window_min


def weekly_due(prefs: dict, local_now: datetime) -> bool:
    day = np.option(prefs, "weekly")
    if day == "Mon":
        return local_now.weekday() == 0 and in_window(local_now, "07:00", LATE_WINDOW_MIN)
    return local_now.weekday() == 6 and in_window(local_now, "18:00", LATE_WINDOW_MIN)


def last_completed_week_end(today: date) -> date:
    """Weeks run Sunday → Saturday in the app, so the summary covers the week that ended on
    the most recent Saturday (yesterday on Sunday evening, two days ago on Monday morning)."""
    return today - timedelta(days=(today.weekday() - 5) % 7 or 7)


def iso_week_key(d: date) -> str:
    y, w, _ = d.isocalendar()
    return f"{y}-W{w:02d}"


# --- loop --------------------------------------------------------------------------------

async def notification_loop() -> None:
    await asyncio.sleep(30)  # let startup finish
    while True:
        try:
            with loop_iteration("notification"):
                # A pass over every push athlete: long-work pool, not the default one.
                await run_long_blocking(run_leased_tick)
        except Exception:
            logger.exception("[notify] tick failed")
        await asyncio.sleep(TICK_SECONDS)


def _lease_key() -> str:
    from app.config import settings

    return f"{TICK_LEASE_KEY}:{settings.APP_ENV}"


def acquire_tick_lease() -> tuple[bool, Optional[str]]:
    """SET NX EX on the tick lease. Returns (run, token): run is True when this replica
    should run the tick, because it took the lease (token identifies this attempt) or Redis
    is not configured / not reachable (token None: every replica ticks, as before; the
    notification_log claims still keep each send to one)."""
    try:
        from app.core.redis import get_sync_redis

        r = get_sync_redis()
        if r is None:
            return True, None
        token = f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex}"
        if r.set(_lease_key(), token, nx=True, ex=TICK_LEASE_SECONDS):
            return True, token
        return False, None
    except Exception:
        logger.warning("[notify] tick lease unavailable; ticking without it", exc_info=True)
        return True, None


def _lease_script(script: str, token: str, *args: Any) -> None:
    from app.core.redis import get_sync_redis

    r = get_sync_redis()
    if r is not None:
        r.eval(script, 1, _lease_key(), token, *args)


def release_tick_lease(token: str) -> None:
    """Drop the lease if this attempt still holds it, so a replica whose ticks fail can't
    keep the healthy ones from ticking."""
    try:
        _lease_script(_LEASE_RELEASE_LUA, token)
    except Exception:
        logger.warning("[notify] releasing tick lease failed", exc_info=True)


def renew_tick_lease(token: str) -> None:
    """Restart the lease's TTL if this attempt still holds it (between chunks)."""
    try:
        _lease_script(_LEASE_RENEW_LUA, token, TICK_LEASE_SECONDS)
    except Exception:
        logger.warning("[notify] renewing tick lease failed", exc_info=True)


def run_leased_tick(now_utc: Optional[datetime] = None) -> bool:
    """run_tick, unless another replica holds this tick's lease. True when it ran."""
    run, token = acquire_tick_lease()
    if not run:
        logger.debug("[notify] tick skipped: another replica holds the lease")
        return False
    try:
        run_tick(now_utc, on_chunk=(lambda: renew_tick_lease(token)) if token else None)
    except Exception:
        if token:
            release_tick_lease(token)
        raise
    return True


def _fetch_pages(build: Any) -> list[dict]:
    """All rows of build() (a filtered select that includes "id"), past PostgREST's 1000-row
    cap. Keyset pages on id, so rows inserted meanwhile can't shift a row into two pages."""
    rows: list[dict] = []
    last: Optional[str] = None
    while True:
        q = build()
        if last is not None:
            q = q.gt("id", last)
        page = q.order("id").limit(PAGE_SIZE).execute().data or []
        rows.extend(page)
        if len(page) < PAGE_SIZE:
            return rows
        last = page[-1]["id"]


def push_athlete_ids(db: Any) -> list[str]:
    """Every athlete with a push token (PostgREST caps a response at 1000 rows, so page)."""
    ids: set[str] = set()
    start = 0
    while True:
        page = (
            db.table("push_tokens").select("athlete_id").order("athlete_id")
            .range(start, start + PAGE_SIZE - 1).execute().data
        ) or []
        ids.update(t["athlete_id"] for t in page)
        if len(page) < PAGE_SIZE:
            return sorted(ids)
        start += PAGE_SIZE


@dataclass
class _AthleteTick:
    """What a tick needs to know about one athlete before deciding anything."""
    aid: str
    prefs: dict
    local_now: datetime
    quiet: bool

    @property
    def today(self) -> str:
        return self.local_now.date().isoformat()

    def debrief_due(self) -> bool:
        if not np.push_enabled(self.prefs, "debrief"):
            return False
        return np.option(self.prefs, "debrief") != "evening" or in_window(self.local_now, "19:00")

    def ready_due(self) -> bool:
        return np.push_enabled(self.prefs, "ready") and readiness_window(self.local_now)

    def sync_due(self) -> bool:
        return np.push_enabled(self.prefs, "sync") and in_window(self.local_now, "09:00")


def _athlete_tick(athlete: dict, now_utc: datetime) -> _AthleteTick:
    prefs = np.effective(athlete.get("notification_settings"))
    offset = coerce_timezone_offset_min(athlete.get("timezone_offset_min"))
    local_now = local_datetime_from_timezone_offset(offset, now_utc)
    return _AthleteTick(athlete["id"], prefs, local_now, np.in_quiet_hours(prefs, local_now))


@dataclass
class ChunkPrefetch:
    """Batched reads for a chunk of athletes, so a tick costs a few queries per chunk
    instead of several per athlete. Only athletes whose check is due are covered; the
    per-athlete functions fetch for themselves when called without it."""
    held: set[str] = field(default_factory=set)  # aids with held debriefs (re-read before sending)
    claimed: set[tuple[str, str, str]] = field(default_factory=set)  # (aid, kind, dedupe_key)
    readiness: dict[str, Optional[dict]] = field(default_factory=dict)  # aid -> today's biometrics row
    providers: dict[str, list[str]] = field(default_factory=dict)  # aid -> oauth providers (sync-due only)
    recent_data: set[str] = field(default_factory=set)  # aids with data within STALE_HOURS


def prefetch_chunk(db: Any, ticks: list[_AthleteTick], now_utc: datetime) -> ChunkPrefetch:
    pre = ChunkPrefetch()
    debrief = [t for t in ticks if t.debrief_due()]
    ready = [t for t in ticks if t.ready_due()]
    sync = [t for t in ticks if t.sync_due()]
    log_ids = sorted({t.aid for t in debrief + ready + sync})
    if not log_ids:
        return pre

    # notification_log: who has held debriefs (same filter as send_held_debriefs; only
    # they re-read them, right before the claim, so the digest key is never stale) and today's
    # ready/sync claims. A claim for local today was made after local midnight, which is
    # less than 24 hours ago, so the held-debrief lookback covers it too.
    since = now_utc - timedelta(hours=HELD_LOOKBACK_HOURS)
    log = _fetch_pages(
        lambda: db.table("notification_log")
        .select("id,athlete_id,kind,dedupe_key,pushed,conversation_id")
        .in_("athlete_id", log_ids)
        .in_("kind", ["debrief", "ready", "sync"])
        .gte("created_at", since.isoformat())
    )
    debrief_ids = {t.aid for t in debrief}
    for r in log:
        aid, kind = r.get("athlete_id"), r.get("kind")
        if kind == "debrief":
            if aid in debrief_ids and r.get("pushed") is False and r.get("conversation_id") is not None:
                pre.held.add(aid)
        else:
            pre.claimed.add((aid, kind, r.get("dedupe_key")))

    # Readiness: today's biometrics row, only for athletes whose push isn't claimed yet.
    ready = [t for t in ready if (t.aid, "ready", t.today) not in pre.claimed]
    if ready:
        rows = _fetch_pages(
            lambda: db.table("biometrics").select("id,athlete_id,date,readiness_score,sleep_duration_min")
            .in_("athlete_id", sorted({t.aid for t in ready}))
            .in_("date", sorted({t.today for t in ready}))
        )
        by_key = {(r.get("athlete_id"), str(r.get("date"))[:10]): r for r in rows}
        for t in ready:
            pre.readiness[t.aid] = by_key.get((t.aid, t.today))

    # Sync problems: connected providers, then whether any data arrived within STALE_HOURS
    # (exactly last_data_at's test: a workout started after now - 48h, or a day whose end,
    # midnight UTC after it, is after now - 48h). Stale athletes go to send_sync_problem.
    sync = [t for t in sync if (t.aid, "sync", t.today) not in pre.claimed]
    if sync:
        tokens = _fetch_pages(
            lambda: db.table("oauth_tokens").select("id,athlete_id,provider")
            .in_("athlete_id", sorted({t.aid for t in sync}))
        )
        for t in sync:
            pre.providers[t.aid] = []
        for r in tokens:
            if r.get("athlete_id") in pre.providers:
                pre.providers[r["athlete_id"]].append(r.get("provider"))
        connected = sorted(a for a, ps in pre.providers.items() if any(p in PROVIDER_NAMES for p in ps))
        if connected:
            cutoff = now_utc - timedelta(hours=STALE_HOURS)
            workouts = _fetch_pages(
                lambda: db.table("workouts").select("id,athlete_id")
                .in_("athlete_id", connected).gt("started_at", cutoff.isoformat())
            )
            pre.recent_data.update(r.get("athlete_id") for r in workouts)
            rest = [a for a in connected if a not in pre.recent_data]
            if rest:
                day_cutoff = cutoff - timedelta(days=1)
                days = _fetch_pages(
                    lambda: db.table("biometrics").select("id,athlete_id,date")
                    .in_("athlete_id", rest).gte("date", day_cutoff.date().isoformat())
                )
                for r in days:
                    day = _parse_dt(str(r.get("date"))[:10])
                    if day and day + timedelta(days=1) > cutoff:
                        pre.recent_data.add(r.get("athlete_id"))
    return pre


def run_tick(now_utc: Optional[datetime] = None, on_chunk: Optional[Callable[[], None]] = None) -> None:
    """One pass over athletes that can receive push. on_chunk runs after each chunk."""
    db = cn.admin_db()
    now_utc = now_utc or datetime.now(timezone.utc)
    with perf_span("notify.tick") as span:
        athlete_ids = push_athlete_ids(db)
        failed = 0
        for i in range(0, len(athlete_ids), ID_CHUNK):
            chunk = athlete_ids[i : i + ID_CHUNK]
            rows = db.table("athletes").select("id,timezone_offset_min,notification_settings").in_("id", chunk).execute().data or []
            pre: Optional[ChunkPrefetch]
            ticks = []
            for a in rows:
                try:
                    ticks.append(_athlete_tick(a, now_utc))
                except Exception:  # expected: tick_athlete hits the same error and logs it
                    pass
            try:
                pre = prefetch_chunk(db, [t for t in ticks if not t.quiet], now_utc)
            except Exception:
                # Fall back to per-athlete reads for this chunk, as before batching.
                logger.warning("[notify] batched reads failed; reading per athlete", exc_info=True)
                pre = None
            for a in rows:
                with log_context(athlete_id=a.get("id")):
                    try:
                        tick_athlete(db, a, now_utc, prefetch=pre)
                    except Exception:
                        failed += 1
                        logger.warning("[notify] tick failed for %s", a.get("id"), exc_info=True)
            if on_chunk is not None:
                on_chunk()
        span.update(athletes=len(athlete_ids), failed=failed)
    if failed:
        logger.warning("[notify] tick done: %s athletes, %s failed", len(athlete_ids), failed)
    else:
        logger.debug("[notify] tick done: %s athletes", len(athlete_ids))


def tick_athlete(db: Any, athlete: dict, now_utc: datetime, prefetch: Optional[ChunkPrefetch] = None) -> None:
    """prefetch: the chunk's batched reads (run_tick). Without it each check reads for itself."""
    t = _athlete_tick(athlete, now_utc)
    aid, prefs, local_now = t.aid, t.prefs, t.local_now

    # Everything is gated on quiet hours before it is claimed: a claim is final, so a send
    # attempted in quiet hours would be lost instead of going out at a later tick.
    if t.quiet:
        return
    if prefetch is None:
        send_held_debriefs(db, aid, prefs, local_now, now_utc)
    elif aid in prefetch.held:
        send_held_debriefs(db, aid, prefs, local_now, now_utc)
    if t.ready_due():
        if prefetch is None:
            send_readiness(db, aid, local_now)
        elif (aid, "ready", t.today) not in prefetch.claimed:  # claimed: sent already today
            send_readiness(db, aid, local_now, bio_row=prefetch.readiness.get(aid, _UNSET))
    if np.push_enabled(prefs, "weekly") and weekly_due(prefs, local_now):
        send_weekly(db, aid, prefs, local_now)
    if t.sync_due():
        if prefetch is None:
            send_sync_problem(db, aid, local_now, now_utc)
        elif (aid, "sync", t.today) not in prefetch.claimed and aid not in prefetch.recent_data:
            send_sync_problem(db, aid, local_now, now_utc, providers=prefetch.providers.get(aid))


# --- debriefs held back (evening digest / quiet hours) --------------------------------------

def send_held_debriefs(db: Any, aid: str, prefs: dict, local_now: datetime, now_utc: Optional[datetime] = None) -> None:
    """Debrief threads created without a push: pushed at 19:00 for the evening digest, or as
    soon as quiet hours end for 'right away'. Looks back past the previous day's digest
    window, so a debrief created after 20:00 goes out in the next day's digest."""
    if not np.push_enabled(prefs, "debrief"):
        return
    evening = np.option(prefs, "debrief") == "evening"
    if evening and not in_window(local_now, "19:00"):
        return
    since = ((now_utc or datetime.now(timezone.utc)) - timedelta(hours=HELD_LOOKBACK_HOURS)).isoformat()
    held = (
        db.table("notification_log")
        .select("id,conversation_id,created_at")
        .eq("athlete_id", aid)
        .eq("kind", "debrief")
        .eq("pushed", False)
        .gte("created_at", since)
        .not_.is_("conversation_id", "null")
        .order("created_at")
        .execute()
    ).data or []
    if not held:
        return
    if not tiers.athlete_has_premium(cn.admin_db(), aid):  # coach notes are premium
        return
    key = f"{local_now.date().isoformat()}-{held[-1]['id']}"
    if not cn.claim(aid, "debrief_digest", key):
        return
    latest = held[-1]["conversation_id"]
    # Service-role reads: scope by athlete too, so a row another user attached to this
    # conversation (RLS checks only the row's own athlete_id) never becomes the push text.
    conv = (
        db.table("coach_conversations").select("title,context")
        .eq("id", latest).eq("athlete_id", aid).limit(1).execute().data
        or [{}]
    )
    title = (conv[0].get("context") or {}).get("title") or "your workout"
    msg = (
        db.table("coach_messages").select("content")
        .eq("conversation_id", latest).eq("athlete_id", aid)
        .order("created_at").limit(1).execute().data
        or [{}]
    )
    n = len(held)
    sent = cn.push_thread(
        db,
        aid,
        type_id="debrief",
        conversation_id=latest,
        title=f"Coach · {title}" if n == 1 else f"Coach · {n} workout debriefs",
        body=cn.first_sentence(msg[0].get("content") or "") if n == 1 else f"Notes on {title} and {n - 1} more. Tap to read.",
        quick_replies=cn.DEBRIEF_QUICK_REPLIES if n == 1 else None,
        prefs=prefs,
        ignore_timing=True,
    )
    if sent:
        _mark_pushed([h["id"] for h in held])


def _mark_pushed(log_ids: list[str]) -> None:
    """cn.mark_log(id, pushed=True) for several rows in one update."""
    if not log_ids:
        return
    try:
        cn.admin_db().table("notification_log").update({"pushed": True}).in_("id", log_ids).execute()
    except Exception:
        logger.warning("[notify] updating notification log failed", exc_info=True, extra={"log_ids": log_ids})


# --- morning readiness -------------------------------------------------------------------

def _readiness_label(score: float) -> str:
    if score >= 67:
        return "ready to train"
    if score >= 34:
        return "train as planned"
    return "take it easy"


def readiness_window(local_now: datetime) -> bool:
    """Morning hours in which a newly recorded sleep sends the readiness push."""
    now_m = local_now.hour * 60 + local_now.minute
    return _minutes(READY_FROM) <= now_m < _minutes(READY_UNTIL)


def readiness_ready(row: Optional[dict]) -> bool:
    """Today's biometrics have last night's sleep and the readiness computed from it.
    (A readiness score alone isn't enough: it's computed from form even with no sleep.)"""
    return bool(row) and float(row.get("sleep_duration_min") or 0) > 0 and row.get("readiness_score") is not None


def send_readiness(db: Any, aid: str, local_now: datetime, bio_row: Optional[dict] = _UNSET) -> None:
    """Sent once a day, as soon as last night's sleep is recorded (checked every tick).
    bio_row: today's biometrics row (None: no row), when the tick already read it."""
    from app.services.push import send_push_to_athlete

    today = local_now.date().isoformat()
    if bio_row is _UNSET:
        bio = db.table("biometrics").select("readiness_score,sleep_duration_min").eq("athlete_id", aid).eq("date", today).limit(1).execute().data or []
        row = bio[0] if bio else None
    else:
        row = bio_row
    if not readiness_ready(row):
        return
    score = row.get("readiness_score")
    if not cn.claim(aid, "ready", today):
        return
    title = f"Readiness {round(float(score))} · {_readiness_label(float(score))}"
    if tiers.athlete_has_premium(cn.admin_db(), aid):
        plans = db.table("training_plans").select("title,duration_min,status").eq("athlete_id", aid).eq("planned_date", today).execute().data or []
        session = next((p for p in plans if p.get("status") != "done"), None)
        if session:
            minutes = int(session.get("duration_min") or 0)
            body = f"Today: {session['title']}, {minutes} min." if minutes > 0 else f"Today: {session['title']}."
        else:
            body = "Nothing planned today. Rest well."
    else:  # training plans are premium: no plan wording for free accounts
        body = "Tap to see last night's sleep and recovery."
    send_push_to_athlete(athlete_id=aid, title=title, body=body, db=db, data={"url": "/readiness", "type": "ready"})


# --- composing coach notes ----------------------------------------------------------------

async def _compose(aid: str, directive: str) -> Optional[str]:
    from app.services.ai_coach import COACH_FAILURE_REPLIES, get_coach_response
    from app.services.consents import ai_allowed

    if not await asyncio.to_thread(ai_allowed, cn.admin_db(), aid):
        logger.info("[notify] skipped: health-data / AI consent missing or withdrawn")
        return None
    try:
        reply, _ = await run_llm_blocking(
            get_coach_response,
            athlete_id=aid,
            message=f"{cn.PUSH_CHANNEL_NOTE}\n\n{directive}",
            current_tss=0.0,
            db=cn.admin_db(),
            conversation_id=None,
            model_name=None,
            timezone_offset_min=None,
            tools_enabled=False,
        )
    except Exception:
        logger.warning("[notify] composing coach note failed", exc_info=True)
        return None
    if not (reply or "").strip() or reply.strip() in COACH_FAILURE_REPLIES:
        logger.info("[notify] coach returned no usable note")
        return None
    return reply.strip()


# --- weekly summary ----------------------------------------------------------------------

def week_numbers(db: Any, aid: str, start: date, end: date) -> dict:
    s, e = start.isoformat(), end.isoformat()
    loads = db.table("tss_history").select("date,daily_tss,ctl,atl,tsb").eq("athlete_id", aid).gte("date", s).lte("date", e).order("date").execute().data or []
    plans = db.table("training_plans").select("target_tss,status,completed_workout_id").eq("athlete_id", aid).gte("planned_date", s).lte("planned_date", e).execute().data or []
    bio = db.table("biometrics").select("sleep_duration_min,hrv_rmssd").eq("athlete_id", aid).gte("date", s).lte("date", e).execute().data or []
    tss = round(sum(float(r.get("daily_tss") or 0) for r in loads))
    planned = round(sum(float(p.get("target_tss") or 0) for p in plans))
    sleeps = [float(b["sleep_duration_min"]) for b in bio if b.get("sleep_duration_min")]
    ctl_change = round(float(loads[-1]["ctl"]) - float(loads[0]["ctl"]), 1) if len(loads) >= 2 and loads[0].get("ctl") is not None else None
    return {
        "tss": tss,
        "planned_tss": planned,
        "pct_of_plan": round(tss / planned * 100) if planned else None,
        "sessions": len(plans),
        "sessions_linked": sum(1 for p in plans if p.get("completed_workout_id")),
        "sessions_done": sum(1 for p in plans if p.get("status") == "done"),
        "fitness_change": ctl_change,
        "form": round(float(loads[-1]["tsb"]), 1) if loads and loads[-1].get("tsb") is not None else None,
        # Already in hours and minutes, so the summary never says "449 minutes".
        "avg_sleep": format_duration_min(sum(sleeps) / len(sleeps), "sleep") if sleeps else None,
    }


def send_weekly(db: Any, aid: str, prefs: dict, local_now: datetime) -> None:
    end = last_completed_week_end(local_now.date())
    start = end - timedelta(days=6)
    week_key = iso_week_key(end)
    # Coach notes are premium (and composing one spends model quota). Checked before the
    # claim, so an upgrade later in the window still gets this week's note.
    if not tiers.athlete_has_premium(cn.admin_db(), aid):
        return
    log_id = cn.claim(aid, "weekly", week_key)
    if not log_id:
        return
    nums = week_numbers(db, aid, start, end)
    nxt = (
        db.table("training_plans")
        .select("title,planned_date,target_tss")
        .eq("athlete_id", aid)
        .gt("planned_date", end.isoformat())
        .lte("planned_date", (end + timedelta(days=7)).isoformat())
        .order("planned_date")
        .execute()
    ).data or []
    reply = asyncio.run(
        _compose(
            aid,
            f"[SYSTEM: Weekly summary for {start:%a %d %b} – {end:%a %d %b}. Numbers: {json.dumps(nums)}. "
            f"Next week's plan: {json.dumps(nxt)}. Write 2-3 sentences: how the week went against the plan, "
            "one thing to protect next week (sleep, recovery, a key session). Quote numbers only from the data "
            "above. Reply with only your <response> block; no tools.]",
        )
    )
    if not reply:
        cn.release_for_retry(aid, "weekly", week_key, log_id, COMPOSE_MAX_ATTEMPTS)
        return
    meta = [f"{nums['tss']} TSS"]
    if nums["pct_of_plan"] is not None:
        diff = nums["pct_of_plan"] - 100
        meta.append(f"{abs(diff)}% {'over' if diff > 0 else 'under'} plan" if diff else "on plan")
    if nums["sessions"]:
        meta.append(f"{nums['sessions_done']} of {nums['sessions']} sessions done")
    label = f"{start.day} {start:%b} – {end.day} {end:%b}"
    context = {"kind": "week", "id": iso_week_key(end), "title": f"Your week · {label}", "meta": " · ".join(meta), "href": "/trends"}
    cid = cn.create_coach_thread(
        aid, title=f"Your week · {label}", trigger="weekly", context=context, message=reply,
        quick_replies=["What's next week?", "Thanks"],
    )
    pushed = cn.push_thread(
        db, aid, type_id="weekly", conversation_id=cid, title=f"Coach · Your week · {label}",
        body=cn.first_sentence(reply), quick_replies=["What's next week?", "Thanks"], prefs=prefs,
    )
    cn.mark_log(log_id, conversation_id=cid, pushed=pushed)


# --- sync problems -----------------------------------------------------------------------

# Strava is not listed: the integration is disabled ("coming soon"), so a stale Strava
# token is not a problem the athlete can fix.
PROVIDER_NAMES = {"garmin": "Garmin", "whoop": "WHOOP", "intervals_icu": "Intervals.icu"}


def _parse_dt(v: Any) -> Optional[datetime]:
    try:
        dt = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    except (TypeError, ValueError):  # expected: unparseable timestamp reads as missing
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def last_data_at(db: Any, aid: str) -> Optional[datetime]:
    """When the latest workout started, or the end of the latest day with daily data
    (whichever is later)."""
    w = db.table("workouts").select("started_at").eq("athlete_id", aid).order("started_at", desc=True).limit(1).execute().data or []
    b = db.table("biometrics").select("date").eq("athlete_id", aid).order("date", desc=True).limit(1).execute().data or []
    day = _parse_dt(str(b[0].get("date"))[:10]) if b else None
    times = [t for t in (_parse_dt(w[0].get("started_at")) if w else None, day + timedelta(days=1) if day else None) if t]
    return max(times) if times else None


def sync_alert_due(previous: list[datetime], now_utc: datetime) -> bool:
    """previous = alerts already sent for this outage. Up to SYNC_MAX_ALERTS, backing off:
    3 days after the first, then 6 days after the second."""
    if len(previous) >= SYNC_MAX_ALERTS:
        return False
    if not previous:
        return True
    gap = timedelta(days=SYNC_FIRST_GAP_DAYS * 2 ** (len(previous) - 1)) - timedelta(hours=2)
    return now_utc - max(previous) >= gap


def send_sync_problem(
    db: Any, aid: str, local_now: datetime, now_utc: datetime, providers: Optional[list[str]] = None,
) -> None:
    """A connected app but no workouts and no daily data for STALE_HOURS. Up to three alerts
    per outage (counted in notification_log since the last data arrived), then silence until
    data arrives again. providers: the athlete's oauth providers, when the tick already read them."""
    from app.services.push import send_push_to_athlete

    if providers is None:
        providers = [r["provider"] for r in (db.table("oauth_tokens").select("provider").eq("athlete_id", aid).execute().data or [])]
    providers = [p for p in providers if p in PROVIDER_NAMES]
    if not providers:
        return
    last = last_data_at(db, aid)
    if last and now_utc - last < timedelta(hours=STALE_HOURS):
        return
    since = last or datetime(2000, 1, 1, tzinfo=timezone.utc)
    sent = (
        db.table("notification_log").select("created_at").eq("athlete_id", aid).eq("kind", "sync")
        .gte("created_at", since.isoformat()).execute().data
    ) or []
    if not sync_alert_due([t for t in (_parse_dt(r.get("created_at")) for r in sent) if t], now_utc):
        return
    if not cn.claim(aid, "sync", local_now.date().isoformat()):
        return
    names = " and ".join(PROVIDER_NAMES[p] for p in providers)
    send_push_to_athlete(
        athlete_id=aid,
        title=f"{names} stopped sending data",
        body=f"Nothing new for {STALE_HOURS // 24} days. Open Connected apps to reconnect.",
        db=db,
        data={"url": "/profile/connections", "type": "sync"},
    )
