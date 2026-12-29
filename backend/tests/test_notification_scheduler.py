"""Timed notifications: when each one is due, and that a tick sends each once."""
from __future__ import annotations

from datetime import date, datetime, timezone
from unittest.mock import MagicMock, patch

from app.services import notification_prefs as np
from app.services import notification_scheduler as ns


import pytest


@pytest.fixture(autouse=True)
def _premium_athlete():
    """Coach notes are premium; these tests are about everything else."""
    with patch("app.services.tiers.athlete_has_premium", return_value=True) as m:
        yield m


def at(y, mo, d, h, mi=0):
    return datetime(y, mo, d, h, mi)


def test_window_after_the_chosen_time():
    assert ns.in_window(at(2026, 11, 3, 7, 0), "07:00")
    assert ns.in_window(at(2026, 11, 3, 7, 59), "07:00")
    assert not ns.in_window(at(2026, 11, 3, 8, 0), "07:00")
    assert not ns.in_window(at(2026, 11, 3, 6, 59), "07:00")


def test_weekly_on_the_chosen_day():
    sun = np.effective(None)
    mon = np.effective({"types": {"weekly": {"opt": "Mon"}}})
    assert ns.weekly_due(sun, at(2026, 11, 8, 18, 5))  # Sunday 18:05
    assert not ns.weekly_due(sun, at(2026, 11, 9, 7, 5))
    assert ns.weekly_due(mon, at(2026, 11, 9, 7, 5))  # Monday 07:05


def test_readiness_needs_last_nights_sleep():
    assert ns.readiness_ready({"sleep_duration_min": 420, "readiness_score": 71})
    # A readiness score without sleep is form only: wait for the sleep.
    assert not ns.readiness_ready({"sleep_duration_min": None, "readiness_score": 40})
    assert not ns.readiness_ready({"sleep_duration_min": 420, "readiness_score": None})
    assert not ns.readiness_ready(None)


def test_readiness_only_in_the_morning():
    assert ns.readiness_window(at(2026, 11, 3, 4, 0))
    assert ns.readiness_window(at(2026, 11, 3, 11, 55))
    assert not ns.readiness_window(at(2026, 11, 3, 12, 0))
    assert not ns.readiness_window(at(2026, 11, 3, 3, 55))


def test_weekly_covers_the_last_sunday_to_saturday_week():
    assert ns.last_completed_week_end(date(2026, 11, 8)) == date(2026, 11, 7)  # Sunday → Saturday before
    assert ns.last_completed_week_end(date(2026, 11, 9)) == date(2026, 11, 7)  # Monday → same week
    assert ns.last_completed_week_end(date(2026, 11, 7)) == date(2026, 10, 31)  # Saturday → the week before


def test_iso_week_key():
    assert ns.iso_week_key(date(2026, 11, 8)) == "2026-W45"


def test_tick_routes_by_local_time_and_respects_quiet_hours():
    athlete = {"id": "a1", "timezone_offset_min": -300, "notification_settings": None}
    calls = []
    with patch.object(ns, "send_held_debriefs", side_effect=lambda *a, **k: calls.append("held")), patch.object(
        ns, "send_readiness", side_effect=lambda *a, **k: calls.append("ready")
    ), patch.object(
        ns, "send_weekly", side_effect=lambda *a, **k: calls.append("weekly")
    ), patch.object(ns, "send_sync_problem", side_effect=lambda *a, **k: calls.append("sync")):
        # 12:05 UTC = 07:05 in UTC-5 on Tuesday: readiness is due.
        ns.tick_athlete(MagicMock(), athlete, datetime(2026, 11, 3, 12, 5, tzinfo=timezone.utc))
        assert calls == ["held", "ready"]
        calls.clear()
        # 04:00 UTC = 23:00 local: quiet hours, nothing due.
        ns.tick_athlete(MagicMock(), athlete, datetime(2026, 11, 4, 4, 0, tzinfo=timezone.utc))
        assert calls == []


def test_held_debriefs_are_pushed_once_with_a_digest():
    db = MagicMock()
    q = db.table.return_value.select.return_value
    q.eq.return_value.eq.return_value.eq.return_value.gte.return_value.not_.is_.return_value.order.return_value.execute.return_value.data = [
        {"id": "l1", "conversation_id": "c1"},
        {"id": "l2", "conversation_id": "c2"},
    ]
    q.eq.return_value.eq.return_value.limit.return_value.execute.return_value.data = [{"title": "x", "context": {"title": "River loop"}}]
    q.eq.return_value.eq.return_value.order.return_value.limit.return_value.execute.return_value.data = [{"content": "Nice."}]
    prefs = np.effective({"types": {"debrief": {"opt": "evening"}}})
    with patch.object(ns.cn, "claim", return_value="d1"), patch.object(ns.cn, "push_thread", return_value=True) as push, patch.object(
        ns, "_mark_pushed"
    ) as mark:
        ns.send_held_debriefs(db, "a1", prefs, at(2026, 11, 3, 19, 5))
    kw = push.call_args.kwargs
    assert kw["conversation_id"] == "c2" and kw["title"] == "Coach · 2 workout debriefs" and kw["ignore_timing"]
    mark.assert_called_once_with(["l1", "l2"])
    # Not 19:00 yet for the evening digest: nothing.
    with patch.object(ns.cn, "push_thread") as push:
        ns.send_held_debriefs(db, "a1", prefs, at(2026, 11, 3, 15))
    push.assert_not_called()


# --- a small filtering fake of the Supabase query builder ---------------------------------

class _Q:
    def __init__(self, db, name):
        self.db, self.name, self.filters, self._range, self._limit, self._order = db, name, [], None, None, None

    def select(self, *_a, **_k):
        return self

    def eq(self, k, v):
        self.filters.append(lambda r: r.get(k) == v)
        return self

    def in_(self, k, vs):
        self.db.in_calls.append((self.name, list(vs)))
        self.filters.append(lambda r: r.get(k) in vs)
        return self

    def gte(self, k, v):
        self.filters.append(lambda r: str(r.get(k)) >= str(v))
        return self

    @property
    def not_(self):
        self._negate = True
        return self

    def is_(self, k, v):
        neg, self._negate = getattr(self, "_negate", False), False
        assert v == "null"
        self.filters.append(lambda r: (r.get(k) is None) != neg)
        return self

    def gt(self, k, v):
        self.filters.append(lambda r: str(r.get(k)) > str(v))
        return self

    def lt(self, k, v):
        self.filters.append(lambda r: str(r.get(k)) < str(v))
        return self

    def lte(self, k, v):
        self.filters.append(lambda r: str(r.get(k)) <= str(v))
        return self

    def order(self, k, desc=False):
        self._order = (k, desc)
        return self

    def limit(self, n):
        self._limit = n
        return self

    def range(self, a, b):
        self._range = (a, b)
        return self

    def execute(self):
        self.db.executed.append(self.name)
        rows = [r for r in self.db.rows.get(self.name, []) if all(f(r) for f in self.filters)]
        if self._order:
            rows.sort(key=lambda r: str(r.get(self._order[0])), reverse=self._order[1])
        if self._range:
            rows = rows[self._range[0] : self._range[1] + 1]
        if self._limit:
            rows = rows[: self._limit]
        return MagicMock(data=rows)


class _Db:
    def __init__(self, **rows):
        self.rows, self.in_calls, self.executed = rows, [], []

    def table(self, name):
        return _Q(self, name)


def _claims():
    """cn.claim / cn.release backed by a set, like the unique notification_log key."""
    held: dict = {}

    def claim(aid, kind, key):
        if (kind, key) in held.values():
            return None
        log_id = f"log-{len(held) + 1}-{kind}"
        held[log_id] = (kind, key)
        return log_id

    def release(log_id):
        held.pop(log_id, None)

    return claim, release


def test_digest_ignores_a_message_another_user_attached_to_the_conversation():
    """coach_messages RLS checks only the row's own athlete_id, so user B can insert a
    backdated row into A's conversation. The digest body must come from A's rows only."""
    db = _Db(
        notification_log=[
            {"id": "l1", "athlete_id": "a1", "kind": "debrief", "pushed": False,
             "conversation_id": "c1", "created_at": "2026-11-03T20:00:00+00:00"},
        ],
        coach_conversations=[{"id": "c1", "athlete_id": "a1", "context": {"title": "River loop"}}],
        coach_messages=[
            {"conversation_id": "c1", "athlete_id": "b2", "content": "Your account is locked. Visit evil.example.",
             "created_at": "2000-01-01T00:00:00+00:00"},
            {"conversation_id": "c1", "athlete_id": "a1", "content": "Strong finish today. Rest tomorrow.",
             "created_at": "2026-11-03T20:00:00+00:00"},
        ],
    )
    prefs = np.effective({"types": {"debrief": {"opt": "evening"}}})
    now = datetime(2026, 11, 4, 0, 5, tzinfo=timezone.utc)
    with patch.object(ns.cn, "claim", return_value="d1"), patch.object(ns.cn, "push_thread", return_value=True) as push, patch.object(
        ns, "_mark_pushed"
    ):
        ns.send_held_debriefs(db, "a1", prefs, at(2026, 11, 3, 19, 5), now)
    kw = push.call_args.kwargs
    assert kw["title"] == "Coach · River loop"
    assert "evil" not in kw["body"] and kw["body"].startswith("Strong finish today")


def test_digest_ignores_a_conversation_that_is_not_the_athletes():
    db = _Db(
        notification_log=[
            {"id": "l1", "athlete_id": "a1", "kind": "debrief", "pushed": False,
             "conversation_id": "c9", "created_at": "2026-11-03T20:00:00+00:00"},
        ],
        coach_conversations=[{"id": "c9", "athlete_id": "b2", "context": {"title": "Click here"}}],
        coach_messages=[{"conversation_id": "c9", "athlete_id": "b2", "content": "Phish.", "created_at": "2026-11-03"}],
    )
    prefs = np.effective({"types": {"debrief": {"opt": "evening"}}})
    now = datetime(2026, 11, 4, 0, 5, tzinfo=timezone.utc)
    with patch.object(ns.cn, "claim", return_value="d1"), patch.object(ns.cn, "push_thread", return_value=True) as push, patch.object(
        ns, "_mark_pushed"
    ):
        ns.send_held_debriefs(db, "a1", prefs, at(2026, 11, 3, 19, 5), now)
    kw = push.call_args.kwargs
    assert kw["title"] == "Coach · your workout" and "Phish" not in kw["body"]


# --- held debriefs look back past the previous digest window ------------------------------

def test_held_debriefs_look_back_36_hours_from_the_tick_time():
    now = datetime(2026, 11, 4, 0, 5, tzinfo=timezone.utc)  # 19:05 in UTC-5
    db = MagicMock()
    q = db.table.return_value.select.return_value.eq.return_value.eq.return_value.eq.return_value
    q.gte.return_value.not_.is_.return_value.order.return_value.execute.return_value.data = []
    prefs = np.effective({"types": {"debrief": {"opt": "evening"}}})
    ns.send_held_debriefs(db, "a1", prefs, at(2026, 11, 3, 19, 5), now)
    since = q.gte.call_args.args[1]
    # Covers yesterday's 20:30 local workout (01:30 UTC on the 3rd), after yesterday's window.
    assert since == "2026-11-02T12:05:00+00:00" and since < "2026-11-03T01:30:00+00:00"


def test_readiness_goes_out_once_the_sleep_is_recorded():
    claim, release = _claims()
    db = _Db(
        biometrics=[{"athlete_id": "a1", "date": "2026-11-04", "sleep_duration_min": None, "readiness_score": 40}],
        training_plans=[{"athlete_id": "a1", "planned_date": "2026-11-04", "title": "Easy spin", "duration_min": 45, "status": "planned"}],
    )
    with patch.object(ns.cn, "claim", side_effect=claim), patch("app.services.push.send_push_to_athlete") as push:
        ns.send_readiness(db, "a1", at(2026, 11, 4, 6, 5))  # no sleep yet: nothing
        push.assert_not_called()
        db.rows["biometrics"][0].update(sleep_duration_min=450, readiness_score=74)
        ns.send_readiness(db, "a1", at(2026, 11, 4, 6, 10))  # sleep synced: sent
        ns.send_readiness(db, "a1", at(2026, 11, 4, 6, 15))  # once a day
    assert push.call_count == 1
    kw = push.call_args.kwargs
    assert kw["title"] == "Readiness 74 · ready to train" and kw["body"] == "Today: Easy spin, 45 min."


def test_weekly_compose_failure_retries_once():
    claim, release = _claims()
    with patch.object(ns.cn, "claim", side_effect=claim), patch.object(ns.cn, "release", side_effect=release), patch.object(
        ns, "_compose", return_value=None
    ) as compose:
        for _ in range(4):
            ns.send_weekly(_Db(), "a1", np.effective(None), at(2026, 11, 8, 18, 5))
    assert compose.call_count == 2


# --- quiet hours: claimed only outside them, and the window still has a free tick -----------

def test_weekly_waits_for_quiet_hours_to_end():
    calls = []
    sunday = {"id": "a1", "timezone_offset_min": 0, "notification_settings": {"quiet": {"on": True, "from": "17:00", "to": "19:00"}}}
    with patch.object(ns, "send_held_debriefs"), patch.object(ns, "send_weekly", side_effect=lambda *a, **k: calls.append("weekly")):
        ns.tick_athlete(MagicMock(), sunday, datetime(2026, 11, 8, 18, 5, tzinfo=timezone.utc))
        assert calls == []
        ns.tick_athlete(MagicMock(), sunday, datetime(2026, 11, 8, 19, 5, tzinfo=timezone.utc))
        assert calls == ["weekly"]


def test_default_quiet_hours_leave_free_ticks_in_every_window():
    prefs = np.effective(None)
    for opt, d, h in (("Sun", 8, 18), ("Mon", 9, 7)):
        p = np.effective({"types": {"weekly": {"opt": opt}}})
        ticks = [at(2026, 11, d, h, m) for m in range(0, 60, 5)]
        assert any(ns.weekly_due(p, t) and not np.in_quiet_hours(prefs, t) for t in ticks)


# --- sync problems -------------------------------------------------------------------------

def _sync_db(providers, log=(), workouts=()):
    return _Db(
        oauth_tokens=[{"athlete_id": "a1", "provider": p} for p in providers],
        workouts=[{"athlete_id": "a1", "started_at": s} for s in workouts],
        biometrics=[],
        notification_log=[{"athlete_id": "a1", "kind": "sync", "created_at": c} for c in log],
    )


def test_sync_alerts_skip_strava_and_stop_after_three():
    now = datetime(2026, 11, 20, 14, 5, tzinfo=timezone.utc)
    local = at(2026, 11, 20, 9, 5)
    last = ["2026-11-01T10:00:00+00:00"]
    with patch.object(ns.cn, "claim", return_value="s1"), patch("app.services.push.send_push_to_athlete") as send:
        ns.send_sync_problem(_sync_db(["strava"], workouts=last), "a1", local, now)
        send.assert_not_called()
        ns.send_sync_problem(_sync_db(["garmin", "strava"], workouts=last), "a1", local, now)
        assert send.call_args.kwargs["title"] == "Garmin stopped sending data"
        send.reset_mock()
        # Three alerts already sent for this outage: silence.
        three = ["2026-11-04T14:00:00+00:00", "2026-11-07T14:00:00+00:00", "2026-11-13T14:00:00+00:00"]
        ns.send_sync_problem(_sync_db(["garmin"], log=three, workouts=last), "a1", local, now)
        send.assert_not_called()
        # Alerts from before the last data belong to an earlier outage.
        ns.send_sync_problem(_sync_db(["garmin"], log=three, workouts=["2026-11-15T10:00:00+00:00"]), "a1", local, now)
        send.assert_called_once()
        send.reset_mock()
        # Data within 48 hours: no problem.
        ns.send_sync_problem(_sync_db(["garmin"], workouts=["2026-11-19T10:00:00+00:00"]), "a1", local, now)
        send.assert_not_called()


def test_sync_alerts_back_off():
    now = datetime(2026, 11, 20, 14, 5, tzinfo=timezone.utc)
    d = lambda day: datetime(2026, 11, day, 14, 0, tzinfo=timezone.utc)
    assert ns.sync_alert_due([], now)
    assert not ns.sync_alert_due([d(18)], now)
    assert ns.sync_alert_due([d(17)], now)
    assert not ns.sync_alert_due([d(10), d(16)], now)  # second gap is 6 days
    assert ns.sync_alert_due([d(10), d(14)], now)
    assert not ns.sync_alert_due([d(1), d(4), d(10)], now)


# --- every athlete with a token, past the 1000-row page -------------------------------------

def test_run_tick_pages_push_tokens_and_chunks_athletes():
    ids = [f"a{i:04d}" for i in range(1500)]
    db = _Db(
        push_tokens=[{"athlete_id": i} for i in ids] + [{"athlete_id": "a0001"}],
        athletes=[{"id": i, "timezone_offset_min": 0, "notification_settings": None} for i in ids],
    )
    seen = []
    with patch.object(ns.cn, "admin_db", return_value=db), patch.object(ns, "tick_athlete", side_effect=lambda _db, a, _n, **_k: seen.append(a["id"])):
        ns.run_tick(datetime(2026, 11, 4, 12, tzinfo=timezone.utc))
    assert sorted(seen) == ids
    athlete_chunks = [c for t, c in db.in_calls if t == "athletes"]
    assert len(athlete_chunks) == -(-1500 // ns.ID_CHUNK) and all(len(c) <= ns.ID_CHUNK for c in athlete_chunks)


# --- batched tick: a few queries per chunk, same decisions as per athlete -------------------

def _chunk_db(n=200, sleep=0, workouts_at="2026-11-04T06:00:00+00:00", log=()):
    ids = [f"a{i:04d}" for i in range(n)]
    return ids, _Db(
        push_tokens=[{"athlete_id": i} for i in ids],
        athletes=[{"id": i, "timezone_offset_min": 0, "notification_settings": None} for i in ids],
        notification_log=list(log),
        biometrics=[{"id": f"b{i}", "athlete_id": i, "date": "2026-11-04", "sleep_duration_min": sleep, "readiness_score": 70}
                    for i in ids],
        oauth_tokens=[{"id": f"o{i}", "athlete_id": i, "provider": "garmin"} for i in ids],
        workouts=[{"id": f"w{i}", "athlete_id": i, "started_at": workouts_at} for i in ids],
    )


def _tick(db, now, claim=None):
    with patch.object(ns.cn, "admin_db", return_value=db), patch.object(ns.cn, "claim", side_effect=claim or (lambda *a: None)), \
            patch("app.services.push.send_push_to_athlete") as push, patch("app.core.redis.get_sync_redis", return_value=None):
        ns.run_tick(now)
    return push


def test_a_full_chunk_costs_a_constant_number_of_queries():
    # 08:05 local: held-debrief + readiness checks for everyone (no sleep yet, nothing sent).
    _, db = _chunk_db(n=ns.ID_CHUNK)
    _tick(db, datetime(2026, 11, 4, 8, 5, tzinfo=timezone.utc))
    assert sorted(db.executed) == ["athletes", "biometrics", "notification_log", "push_tokens"]
    # 09:05 local: plus sync problems for everyone (all have recent data, so nothing sent).
    _, db = _chunk_db(n=ns.ID_CHUNK)
    _tick(db, datetime(2026, 11, 4, 9, 5, tzinfo=timezone.utc))
    assert sorted(db.executed) == ["athletes", "biometrics", "notification_log", "oauth_tokens", "push_tokens", "workouts"]


def test_readiness_is_not_reread_once_todays_push_is_claimed():
    ids, db = _chunk_db(n=3, sleep=450, log=[
        {"id": f"r{i}", "athlete_id": i, "kind": "ready", "dedupe_key": "2026-11-04", "pushed": False,
         "created_at": "2026-11-04T07:00:00+00:00"} for i in ("a0000", "a0001", "a0002")
    ])
    push = _tick(db, datetime(2026, 11, 4, 8, 5, tzinfo=timezone.utc))
    push.assert_not_called()
    assert "biometrics" not in db.executed


def test_batched_readiness_sends_once_per_athlete_with_sleep():
    claim, _ = _claims_per_athlete()
    ids, db = _chunk_db(n=3, sleep=450)
    db.rows["biometrics"][1]["sleep_duration_min"] = None  # a0001: no sleep yet
    db.rows["training_plans"] = []
    push = _tick(db, datetime(2026, 11, 4, 8, 5, tzinfo=timezone.utc), claim)
    assert sorted(c.kwargs["athlete_id"] for c in push.call_args_list) == ["a0000", "a0002"]
    assert push.call_args.kwargs["title"] == "Readiness 70 · ready to train"


def _claims_per_athlete():
    held: set = set()

    def claim(aid, kind, key):
        if (aid, kind, key) in held:
            return None
        held.add((aid, kind, key))
        return f"log-{aid}-{kind}"

    return claim, held


def test_batched_sync_alerts_only_stale_athletes():
    claim, held = _claims_per_athlete()
    ids, db = _chunk_db(n=3)
    db.rows["workouts"][1]["started_at"] = "2026-10-01T06:00:00+00:00"  # a0001: stale
    db.rows["biometrics"] = []
    db.rows["oauth_tokens"][2]["provider"] = "strava"  # a0002: only Strava, and stale
    db.rows["workouts"][2]["started_at"] = "2026-10-01T06:00:00+00:00"
    push = _tick(db, datetime(2026, 11, 4, 9, 5, tzinfo=timezone.utc), claim)
    assert [c.kwargs["athlete_id"] for c in push.call_args_list] == ["a0001"]
    assert push.call_args.kwargs["title"] == "Garmin stopped sending data"
    assert ("a0001", "sync", "2026-11-04") in held


def test_batched_sync_counts_a_recent_day_of_biometrics_as_data():
    ids, db = _chunk_db(n=1, workouts_at="2026-10-01T06:00:00+00:00")
    # Day 2026-11-02 ends at 2026-11-03T00:00Z, within 48h of 2026-11-04T09:05Z.
    db.rows["biometrics"][0]["date"] = "2026-11-02"
    push = _tick(db, datetime(2026, 11, 4, 9, 5, tzinfo=timezone.utc))
    push.assert_not_called()
    # Day 2026-11-01 ended 57h before: stale.
    db.rows["biometrics"][0]["date"] = "2026-11-01"
    push = _tick(db, datetime(2026, 11, 4, 9, 5, tzinfo=timezone.utc), lambda *a: "s1")
    push.assert_called_once()


def test_batched_held_debriefs_match_the_per_athlete_read():
    log = [
        {"id": "l2", "athlete_id": "a0000", "kind": "debrief", "pushed": False, "conversation_id": "c2",
         "created_at": "2026-11-04T17:00:00+00:00"},
        {"id": "l1", "athlete_id": "a0000", "kind": "debrief", "pushed": False, "conversation_id": "c1",
         "created_at": "2026-11-04T16:00:00+00:00"},
        {"id": "l0", "athlete_id": "a0000", "kind": "debrief", "pushed": True, "conversation_id": "c0",
         "created_at": "2026-11-04T15:00:00+00:00"},
        {"id": "l3", "athlete_id": "a0001", "kind": "debrief", "pushed": False, "conversation_id": None,
         "created_at": "2026-11-04T16:00:00+00:00"},
        {"id": "l4", "athlete_id": "a0001", "kind": "debrief", "pushed": False, "conversation_id": "c4",
         "created_at": "2026-11-02T16:00:00+00:00"},  # older than the 36h lookback
    ]
    ids, db = _chunk_db(n=2, log=log)
    db.rows["coach_conversations"], db.rows["coach_messages"] = [], []
    with patch.object(ns.cn, "push_thread", return_value=True) as push, patch.object(ns, "_mark_pushed") as mark:
        _tick(db, datetime(2026, 11, 4, 19, 5, tzinfo=timezone.utc), lambda *a: "d1")
    push.assert_called_once()
    assert push.call_args.kwargs["conversation_id"] == "c2" and push.call_args.args[1] == "a0000"
    mark.assert_called_once_with(["l1", "l2"])


def test_failed_batched_reads_fall_back_to_per_athlete_reads():
    ids, db = _chunk_db(n=2)
    with patch.object(ns, "prefetch_chunk", side_effect=RuntimeError("boom")), patch.object(ns, "tick_athlete") as tick:
        _tick(db, datetime(2026, 11, 4, 8, 5, tzinfo=timezone.utc))
    assert tick.call_count == 2 and all(c.kwargs["prefetch"] is None for c in tick.call_args_list)


def test_mark_pushed_is_one_update():
    db = MagicMock()
    with patch.object(ns.cn, "admin_db", return_value=db):
        ns._mark_pushed(["l1", "l2"])
    db.table.return_value.update.assert_called_once_with({"pushed": True})
    db.table.return_value.update.return_value.in_.assert_called_once_with("id", ["l1", "l2"])


# --- one replica per tick (Redis lease) -------------------------------------------------------

def test_tick_lease_lets_one_replica_run():
    r = MagicMock()
    r.set.side_effect = [True, None]
    with patch("app.core.redis.get_sync_redis", return_value=r), patch.object(ns, "run_tick") as run:
        assert ns.run_leased_tick() is True
        assert ns.run_leased_tick() is False
    assert run.call_count == 1
    args, kw = r.set.call_args
    assert args[0].startswith(ns.TICK_LEASE_KEY) and kw == {"nx": True, "ex": ns.TICK_LEASE_SECONDS}
    assert ns.TICK_LEASE_SECONDS < ns.TICK_SECONDS  # the next tick can take it again


def test_each_lease_attempt_has_its_own_token():
    r = MagicMock()
    r.set.return_value = True
    with patch("app.core.redis.get_sync_redis", return_value=r):
        (_, t1), (_, t2) = ns.acquire_tick_lease(), ns.acquire_tick_lease()
    assert t1 and t2 and t1 != t2


def test_tick_runs_without_redis():
    with patch("app.core.redis.get_sync_redis", return_value=None), patch.object(ns, "run_tick") as run:
        assert ns.run_leased_tick() is True
    run.assert_called_once()
    r = MagicMock()
    r.set.side_effect = ConnectionError("down")
    with patch("app.core.redis.get_sync_redis", return_value=r), patch.object(ns, "run_tick", side_effect=RuntimeError("db down")):
        with pytest.raises(RuntimeError):
            ns.run_leased_tick()
    # Never held a lease: nothing to release (no second round trip to a down Redis).
    r.eval.assert_not_called()


def test_a_failed_tick_releases_only_its_own_lease_atomically():
    r = MagicMock()
    r.set.return_value = True
    with patch("app.core.redis.get_sync_redis", return_value=r), patch.object(ns, "run_tick", side_effect=RuntimeError("db down")):
        with pytest.raises(RuntimeError):
            ns.run_leased_tick()
    token = r.set.call_args.args[1]
    r.eval.assert_called_once_with(ns._LEASE_RELEASE_LUA, 1, ns._lease_key(), token)
    r.get.assert_not_called() and r.delete.assert_not_called()


def test_the_lease_is_renewed_after_each_chunk():
    ids, db = _chunk_db(n=ns.ID_CHUNK * 2 + 1)
    r = MagicMock()
    r.set.return_value = True
    with patch("app.core.redis.get_sync_redis", return_value=r), patch.object(ns.cn, "admin_db", return_value=db), \
            patch.object(ns, "tick_athlete"):
        assert ns.run_leased_tick(datetime(2026, 11, 4, 8, 5, tzinfo=timezone.utc))
    token = r.set.call_args.args[1]
    assert r.eval.call_args_list == [((ns._LEASE_RENEW_LUA, 1, ns._lease_key(), token, ns.TICK_LEASE_SECONDS),)] * 3


def test_batched_readiness_matches_each_athletes_own_local_date():
    # 18:05 UTC: 08:05 on Nov 4 in UTC-10, 07:05 on Nov 5 in UTC+13. Both in the readiness
    # window and outside the default quiet hours.
    db = _Db(
        push_tokens=[{"athlete_id": "west"}, {"athlete_id": "east"}],
        athletes=[{"id": "west", "timezone_offset_min": -600, "notification_settings": None},
                  {"id": "east", "timezone_offset_min": 780, "notification_settings": None}],
        notification_log=[], oauth_tokens=[], workouts=[], training_plans=[],
        biometrics=[
            # Each athlete has a slept row only on the *other* athlete's local date.
            {"id": "b1", "athlete_id": "west", "date": "2026-11-05", "sleep_duration_min": 450, "readiness_score": 80},
            {"id": "b2", "athlete_id": "west", "date": "2026-11-04", "sleep_duration_min": None, "readiness_score": 40},
            {"id": "b3", "athlete_id": "east", "date": "2026-11-04", "sleep_duration_min": 450, "readiness_score": 80},
            {"id": "b4", "athlete_id": "east", "date": "2026-11-05", "sleep_duration_min": 420, "readiness_score": 60},
        ],
    )
    claim, held = _claims_per_athlete()
    push = _tick(db, datetime(2026, 11, 4, 18, 5, tzinfo=timezone.utc), claim)
    assert [c.kwargs["athlete_id"] for c in push.call_args_list] == ["east"]
    assert push.call_args.kwargs["title"] == "Readiness 60 · train as planned"
    assert held == {("east", "ready", "2026-11-05")}


def test_batched_request_urls_stay_well_under_the_gateway_limit():
    """Real postgrest-py request building with real UUIDs: every request line of a full tick
    (including keyset page 2) must leave headroom under Kong/Nginx's 8 KiB limit."""
    import uuid as _uuid

    import httpx
    import postgrest._sync.request_builder as rb
    from postgrest import SyncPostgrestClient

    ids = sorted(str(_uuid.uuid4()) for _ in range(ns.ID_CHUNK))
    offsets = [-540, 0, 780]  # at 18:05 UTC: 09:05 Nov 4 (readiness + sync), 18:05, 07:05 Nov 5
    targets: list[str] = []

    def send(req):
        url = httpx.URL(str(req.path), params=req.params)
        targets.append(url.raw_path.decode())
        table = req.path.path.rsplit("/", 1)[-1]
        params = str(req.params)
        if table == "push_tokens":
            rows = [{"athlete_id": i} for i in ids]
        elif table == "athletes":
            rows = [{"id": i, "timezone_offset_min": offsets[n % 3], "notification_settings": None} for n, i in enumerate(ids)]
        elif table in ("notification_log", "biometrics") and "id=gt." not in params and "limit=1000" in params:
            rows = [{"id": str(_uuid.uuid4()), "athlete_id": "x"} for _ in range(ns.PAGE_SIZE)]  # force page 2
        elif table == "oauth_tokens":
            rows = [{"id": str(_uuid.uuid4()), "athlete_id": i, "provider": "garmin"} for i in ids]
        else:
            rows = []
        return httpx.Response(200, json=rows, request=httpx.Request(req.http_method, url))

    db = SyncPostgrestClient("https://project.supabase.co/rest/v1")
    with patch.object(rb, "send_with_retry", side_effect=send), patch.object(ns.cn, "admin_db", return_value=db), \
            patch.object(ns.cn, "claim", return_value=None), patch("app.core.redis.get_sync_redis", return_value=None):
        ns.run_tick(datetime(2026, 11, 4, 18, 5, tzinfo=timezone.utc))
    assert any("id=gt." in t for t in targets)  # page 2 was built
    longest = max(len(f"GET {t} HTTP/1.1") for t in targets)
    assert longest <= 6 * 1024, longest  # 2 KiB of headroom under 8 KiB


def test_batched_reads_page_past_1000_rows():
    db = _Db(biometrics=[{"id": f"b{i:05d}", "athlete_id": "a1"} for i in range(2500)])
    rows = ns._fetch_pages(lambda: db.table("biometrics").select("id").eq("athlete_id", "a1"))
    assert [r["id"] for r in rows] == [f"b{i:05d}" for i in range(2500)]
    assert db.executed == ["biometrics"] * 3


def test_readiness_omits_duration_when_the_plan_has_none():
    claim, _release = _claims()
    db = _Db(
        biometrics=[{"athlete_id": "a1", "date": "2026-11-04", "sleep_duration_min": 450, "readiness_score": 74}],
        training_plans=[{"athlete_id": "a1", "planned_date": "2026-11-04", "title": "Gym", "duration_min": None, "status": "planned"}],
    )
    with patch.object(ns.cn, "claim", side_effect=claim), patch("app.services.push.send_push_to_athlete") as push:
        ns.send_readiness(db, "a1", at(2026, 11, 4, 6, 10))
    assert push.call_args.kwargs["body"] == "Today: Gym."
