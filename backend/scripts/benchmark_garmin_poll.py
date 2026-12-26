"""Query-count benchmark for one Garmin poll tick (no live stack: an in-memory fake db).

An athlete with N stored workouts (some at TSS 0) is polled; the poll window holds activities
that are already stored, streams included. Reports db.table() calls, rows read and approximate
bytes read (JSON size of the rows returned), plus whether the TSS recompute / PMC rebuild ran.

    cd backend && python scripts/benchmark_garmin_poll.py [--workouts 2000] [--reseen 2] [--zero-tss 20]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
from collections import Counter
import operator
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.services import garmin as garmin_service  # noqa: E402
from app.services import processing  # noqa: E402

_CMP = {">=": operator.ge, "<=": operator.le, "<": operator.lt, ">": operator.gt, "!=": operator.ne}
_RAW = {"laps": [{"i": i, "watts": 200 + i, "hr": 140 + i % 20} for i in range(60)], "splits": list(range(200))}


def _matches_or(row: dict, expr: str) -> bool:
    """Evaluate the subset of PostgREST or=() syntax the recompute filter uses."""

    def split_top(s: str) -> list[str]:
        out, depth, cur = [], 0, ""
        for ch in s:
            if ch == "," and depth == 0:
                out.append(cur)
                cur = ""
                continue
            depth += ch == "("
            depth -= ch == ")"
            cur += ch
        return out + [cur]

    def ev(term: str) -> bool:
        m = re.fullmatch(r"(and|or)\((.*)\)", term)
        if m:
            parts = [ev(t) for t in split_top(m.group(2))]
            return all(parts) if m.group(1) == "and" else any(parts)
        col, op, *rest = term.split(".")
        val = row.get(col)
        if op == "is":
            return val is None
        if op == "not":
            return val is not None
        if op == "eq":
            return val is not None and float(val) == float(rest[0])
        if op == "neq":
            return val is not None and float(val) != float(rest[0])
        raise ValueError(term)

    return any(ev(t) for t in split_top(expr))


class Q:
    def __init__(self, db: "FakeDB", table: str):
        self.db, self.table, self.op = db, table, "select"
        self.cols, self.eqs, self.or_expr, self.rng, self._single, self.payload = "*", {}, None, None, False, None
        self.cmps: list[tuple[str, str, object]] = []

    def select(self, cols="*", *a, **k):
        self.cols = cols
        return self

    def eq(self, col, val):
        self.eqs[col] = val
        return self

    def gte(self, col, val):
        self.cmps.append((col, ">=", val))
        return self

    def lte(self, col, val):
        self.cmps.append((col, "<=", val))
        return self

    def lt(self, col, val):
        self.cmps.append((col, "<", val))
        return self

    def gt(self, col, val):
        self.cmps.append((col, ">", val))
        return self

    def neq(self, col, val):
        self.cmps.append((col, "!=", val))
        return self

    def or_(self, expr, *a, **k):
        self.or_expr = expr
        return self

    def range(self, a, b):
        self.rng = (a, b)
        return self

    def maybe_single(self):
        self._single = True
        return self

    single = maybe_single

    def update(self, payload):
        self.op, self.payload = "update", payload
        return self

    def insert(self, payload):
        self.op, self.payload = "insert", payload
        return self

    def upsert(self, payload, *a, **k):
        self.op, self.payload = "upsert", payload
        return self

    def delete(self):
        self.op = "delete"
        return self

    @property
    def not_(self):
        return self

    def __getattr__(self, name):  # order / limit / lt / gt / gte / lte / neq / is_ / in_ ...
        return lambda *a, **k: self

    def _project(self, row):
        if self.cols == "*":
            return dict(row)
        return {c: row.get(c) for c in self.cols.split(",")}

    def execute(self):
        data = self.db.run(self)
        rows = data if isinstance(data, list) else ([data] if data else [])
        self.db.rows_read += len(rows) if self.op == "select" else 0
        if self.op == "select":
            self.db.bytes_read += sum(len(json.dumps(r, default=str)) for r in rows)
        return SimpleNamespace(data=data)


class FakeDB:
    def __init__(self, workouts: list[dict]):
        self.workouts = {w["id"]: w for w in workouts}
        self.streams_stored: set[str] = set()
        self.calls: Counter = Counter()
        self.rows_read = 0
        self.bytes_read = 0
        self._next = 0

    def reset(self):
        self.calls.clear()
        self.rows_read = self.bytes_read = 0

    def table(self, name):
        self.calls[name] += 1
        return Q(self, name)

    def run(self, q: Q):
        if q.table == "athletes":
            return {"max_hr": 190, "resting_hr": 50, "threshold_hr": 170, "gender": "male", "timezone_offset_min": 0}
        if q.table == "activity_streams":
            wid = q.eqs.get("workout_id")
            return [{"workout_id": wid}] if q.op == "select" and wid in self.streams_stored else []
        if q.table != "workouts":
            return [] if not q._single else None
        if q.op == "insert":
            self._next += 1
            row = {"id": f"new{self._next}", **q.payload}
            self.workouts[row["id"]] = row
            return [row]
        if q.op == "update":
            wid = q.eqs.get("id")
            if wid in self.workouts:
                self.workouts[wid].update(q.payload)
                return [dict(self.workouts[wid])]
            return []
        if q.op != "select":
            return []
        rows = [w for w in self.workouts.values() if all(w.get(k) == v for k, v in q.eqs.items())]
        for col, op, val in q.cmps:
            if col in ("started_at", "ended_at"):
                key = lambda v: datetime.fromisoformat(str(v).replace("Z", "+00:00"))  # noqa: E731
                rows = [w for w in rows if w.get(col) and _CMP[op](key(w[col]), key(val))]
            else:
                rows = [w for w in rows if _CMP[op](w.get(col), val)]
        if q.or_expr:
            rows = [w for w in rows if _matches_or(w, q.or_expr)]
        if q._single:
            return q._project(rows[0]) if rows else None
        rows.sort(key=lambda r: r["started_at"], reverse=True)
        if q.rng:
            rows = rows[q.rng[0] : q.rng[1] + 1]
        return [q._project(r) for r in rows]


def _activity(i: int) -> dict:
    return {
        "activityId": 9_000_000 + i,
        "startTimeGMT": f"2026-12-2{4 + i % 2} {6 + i:02d}:00:00",
        "duration": 3600,
        "activityType": {"typeKey": "running"},
        "averageHR": 145,
        "maxHR": 172,
        "averageSpeed": 3.0,
        "distance": 10000,
        "activityName": f"Run {i}",
    }


def _stored_workouts(n: int, zero: int) -> list[dict]:
    out = []
    for i in range(n):
        row = {
            "id": f"w{i}",
            "athlete_id": "a1",
            "source": "strava",
            "sport": "bike",
            "started_at": (datetime(2021, 1, 1, 7, tzinfo=timezone.utc) + timedelta(days=i)).isoformat(),
            "duration_seconds": 3600,
            "tss": 60.0,
            "strain_score": 8,
            "raw_strava_payload": _RAW,
            "intervals": _RAW["laps"],
            "splits": _RAW["splits"],
        }
        if i < zero:
            row["tss"] = 0.0
            if i % 2:  # half are a lift / mobility with no heart rate: they always score 0
                row["sport"] = "strength"
            else:  # the rest have zones (scorable once the athlete's anchors are set)
                row["hr_zone_2_pct"] = 100
        out.append(row)
    return out


async def _poll(db, activities):
    client = MagicMock()
    client.get_activities_by_date.return_value = activities
    recompute_calls = Counter()
    real_recompute = garmin_service.recompute_workout_tss_for_athlete

    async def counting_recompute(*a, **k):
        recompute_calls["recompute_workout_tss_for_athlete"] += 1
        return await real_recompute(*a, **k)

    with patch.object(garmin_service, "get_client_for_athlete", return_value=client), patch.object(
        garmin_service, "persist_session"
    ), patch.object(garmin_service, "download_and_parse_fit", return_value=({}, [])), patch.object(
        garmin_service, "recompute_workout_tss_for_athlete", counting_recompute
    ), patch.object(
        garmin_service, "recalculate_tss_history", side_effect=lambda *a: recompute_calls.update(["recalculate_tss_history"])
    ), patch.object(garmin_service, "invalidate_context_cache"), patch.object(
        garmin_service, "GARMIN_REQUEST_GAP_S", 0
    ), patch("app.services.coach_notifications.post_workout_debrief", AsyncMock()), patch(
        "app.services.plan_matching.auto_match_safe"
    ), patch("app.core.body_cache.get_redis", return_value=None), patch.object(
        processing, "spawn_background", side_effect=lambda c: c.close() if hasattr(c, "close") else None
    ), patch.object(garmin_service, "spawn_background", side_effect=lambda c: c.close()):
        await garmin_service.sync_activities_for_athlete("a1", db, date(2026, 12, 24), date(2026, 12, 25))
    return recompute_calls


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--workouts", type=int, default=2000)
    ap.add_argument("--reseen", type=int, default=2)
    ap.add_argument("--zero-tss", type=int, default=20)
    ap.add_argument("--new", type=int, default=0, help="activities first seen on the measured tick")
    args = ap.parse_args()

    db = FakeDB(_stored_workouts(args.workouts, args.zero_tss))
    activities = [_activity(i) for i in range(args.reseen)]
    # First poll stores the activities (and their streams); the benchmark is the next tick,
    # which sees the same activities again.
    await _poll(db, activities)
    db.streams_stored.update(w for w in db.workouts if w.startswith("new"))
    db.reset()

    activities += [_activity(args.reseen + i) for i in range(args.new)]
    recompute_calls = await _poll(db, activities)
    print(json.dumps({
        "stored_workouts": args.workouts,
        "reseen_activities": args.reseen,
        "zero_tss_workouts": args.zero_tss,
        "new_activities": args.new,
        "table_calls_total": sum(db.calls.values()),
        "table_calls": dict(sorted(db.calls.items())),
        "rows_read": db.rows_read,
        "approx_bytes_read": db.bytes_read,
        **{k: recompute_calls.get(k, 0) for k in ("recompute_workout_tss_for_athlete", "recalculate_tss_history")},
    }, indent=2))


if __name__ == "__main__":
    asyncio.run(main())
