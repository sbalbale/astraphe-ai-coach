"""drop_cross_source_duplicates (bisect index) matches the original O(n^2) scan."""

from __future__ import annotations

import random
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from app.services.day_strain import (
    DUPLICATE_DURATION_TOLERANCE,
    DUPLICATE_START_TOLERANCE_S,
    _parse_ts,
    _workout_seconds,
    drop_cross_source_duplicates,
)


def _source_rank(source: Any) -> int:
    from app.services.processing import SOURCE_PRIORITY

    try:
        return SOURCE_PRIORITY.index(str(source or "manual"))
    except ValueError:  # expected: unknown source ranks last
        return len(SOURCE_PRIORITY)


def _reference(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The pre-bisect algorithm, verbatim."""
    if len(rows) < 2:
        return list(rows)
    order = sorted(range(len(rows)), key=lambda i: _source_rank(rows[i].get("source")))
    kept: list[int] = []
    for i in order:
        w = rows[i]
        start = _parse_ts(w.get("started_at"))
        dur = _workout_seconds(w)
        sport = str(w.get("sport") or "").lower()
        duplicate = False
        for k in kept:
            o = rows[k]
            if not w.get("source") or not o.get("source") or w.get("source") == o.get("source"):
                continue
            if sport != str(o.get("sport") or "").lower():
                continue
            o_start = _parse_ts(o.get("started_at"))
            if start is None or o_start is None or abs((start - o_start).total_seconds()) > DUPLICATE_START_TOLERANCE_S:
                continue
            o_dur = _workout_seconds(o)
            longest = max(dur, o_dur)
            if longest > 0 and abs(dur - o_dur) / longest <= DUPLICATE_DURATION_TOLERANCE:
                duplicate = True
                break
        if not duplicate:
            kept.append(i)
    keep = set(kept)
    return [r for i, r in enumerate(rows) if i in keep]


SOURCES = ["garmin", "strava", "whoop", "intervals_icu", "manual", "hr_detected", "healthkit", "unknown_src", None, ""]
SPORTS = ["run", "Run", "ride", "swim", None, ""]


def _fmt(dt: datetime, rng: random.Random) -> str:
    style = rng.randrange(4)
    if style == 0:
        return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    if style == 1:
        return dt.isoformat()
    if style == 2:  # naive -> read as UTC
        return dt.replace(tzinfo=None).isoformat()
    return dt.astimezone(timezone(timedelta(hours=-5))).isoformat()


def _rows(rng: random.Random, n: int, sources: list[Any], spread_s: int) -> list[dict[str, Any]]:
    base = datetime(2026, 5, 1, 6, 0, tzinfo=timezone.utc)
    rows: list[dict[str, Any]] = []
    for idx in range(n):
        if rows and rng.random() < 0.4:
            # Near-copy of an earlier row from (maybe) another source.
            src = rng.choice(rows)
            start = _parse_ts(src["started_at"]) or base
            start += timedelta(seconds=rng.choice([0, 1, 59, 119, 120, 121, -120, -121, rng.randint(-300, 300)]))
            dur = int((src.get("duration_seconds") or 3600) * rng.choice([1.0, 0.9, 0.91, 1.1, 1.12, rng.uniform(0.5, 1.5)]))
            sport = src.get("sport") if rng.random() < 0.85 else rng.choice(SPORTS)
        else:
            start = base + timedelta(seconds=rng.randint(0, spread_s))
            dur = rng.choice([0, 600, 1800, 3600, rng.randint(1, 10_000)])
            sport = rng.choice(SPORTS)
        row: dict[str, Any] = {"id": idx, "source": rng.choice(sources), "sport": sport}
        r = rng.random()
        if r < 0.05:
            row["started_at"] = None
        elif r < 0.07:
            row["started_at"] = "not-a-date"
        else:
            row["started_at"] = _fmt(start, rng)
        if rng.random() < 0.8:
            row["duration_seconds"] = dur
        else:
            row["ended_at"] = _fmt(start + timedelta(seconds=dur), rng)
        rows.append(row)
    return rows


@pytest.mark.parametrize("seed", range(12))
@pytest.mark.parametrize(
    "sources,spread_s",
    [
        (SOURCES, 3 * 86400),  # mixed, sparse
        (SOURCES, 1800),  # mixed, heavily overlapping
        (["garmin", "strava"], 600),
        (["whoop", "intervals_icu", "manual", "hr_detected"], 86400),
        (["garmin"], 600),  # single source: never merged
    ],
)
def test_matches_reference(seed: int, sources: list[Any], spread_s: int) -> None:
    rng = random.Random(seed * 1000 + spread_s)
    for n in (0, 1, 2, 5, 40, 200):
        rows = _rows(rng, n, sources, spread_s)
        assert drop_cross_source_duplicates(rows) == _reference(rows)


def test_rank_order_semantics_chain() -> None:
    # Priority order is garmin, whoop, strava. Strava (10:02) duplicates both garmin
    # (10:00) and whoop (10:04); whoop is 4 min from garmin so both are kept, and strava
    # is dropped against whichever kept row it hits first. Output keeps input order.
    rows = [
        {"source": "strava", "sport": "run", "started_at": "2026-05-20T10:02:00Z", "duration_seconds": 3600},
        {"source": "whoop", "sport": "run", "started_at": "2026-05-20T10:04:00Z", "duration_seconds": 3600},
        {"source": "garmin", "sport": "run", "started_at": "2026-05-20T10:00:00Z", "duration_seconds": 3600},
    ]
    assert drop_cross_source_duplicates(rows) == _reference(rows) == [rows[1], rows[2]]


def test_extreme_dates_do_not_overflow() -> None:
    rows = [
        {"source": "garmin", "sport": "run", "started_at": "0001-01-01T00:00:30Z", "duration_seconds": 60},
        {"source": "strava", "sport": "run", "started_at": "0001-01-01T00:01:00Z", "duration_seconds": 60},
        {"source": "garmin", "sport": "run", "started_at": "9999-12-31T23:59:00Z", "duration_seconds": 60},
        {"source": "strava", "sport": "run", "started_at": "9999-12-31T23:58:30Z", "duration_seconds": 60},
    ]
    assert drop_cross_source_duplicates(rows) == _reference(rows) == [rows[0], rows[2]]


@pytest.mark.parametrize(
    "a,b",
    [
        # Hours apart in UTC, within 2 minutes on the wall clock, near datetime.min/max.
        ("0001-01-01T00:05:00Z", "0001-01-01T00:00:30-05:00"),
        ("0001-01-01T00:00:30+05:00", "0001-01-01T00:00:30Z"),
        ("9999-12-31T23:55:00Z", "9999-12-31T23:59:30+05:00"),
        ("9999-12-31T23:59:30-05:00", "9999-12-31T23:59:30Z"),
    ],
)
def test_extreme_dates_with_offsets_are_not_duplicates(a: str, b: str) -> None:
    rows = [
        {"source": "garmin", "sport": "run", "started_at": a, "duration_seconds": 60},
        {"source": "strava", "sport": "run", "started_at": b, "duration_seconds": 60},
    ]
    assert drop_cross_source_duplicates(rows) == _reference(rows) == rows
