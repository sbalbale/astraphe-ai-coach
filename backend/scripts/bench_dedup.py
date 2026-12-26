"""Benchmark drop_cross_source_duplicates on synthetic mixed-source histories.

Run from the repo root:  backend/.venv/bin/python backend/scripts/bench_dedup.py
"""

from __future__ import annotations

import random
import sys
import timeit
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.services.day_strain import drop_cross_source_duplicates  # noqa: E402

SOURCES = ["garmin", "strava", "whoop", "intervals_icu", "manual", "hr_detected"]
SPORTS = ["run", "ride", "swim", "strength"]


def make_rows(n: int, seed: int = 0) -> list[dict]:
    """~1 workout/day with ~30% recorded by a second source within the tolerance."""
    rng = random.Random(seed)
    base = datetime(2020, 1, 1, 6, 0, tzinfo=timezone.utc)
    rows: list[dict] = []
    day = 0
    while len(rows) < n:
        start = base + timedelta(days=day, seconds=rng.randint(0, 12 * 3600))
        dur = rng.randint(1200, 7200)
        sport = rng.choice(SPORTS)
        src = rng.choice(SOURCES)
        rows.append({"source": src, "sport": sport, "started_at": start.isoformat().replace("+00:00", "Z"), "duration_seconds": dur})
        if rng.random() < 0.3 and len(rows) < n:
            other = rng.choice([s for s in SOURCES if s != src])
            s2 = start + timedelta(seconds=rng.randint(-90, 90))
            rows.append({"source": other, "sport": sport, "started_at": s2.isoformat(), "ended_at": (s2 + timedelta(seconds=int(dur * rng.uniform(0.95, 1.05)))).isoformat()})
        day += 1
    rng.shuffle(rows)
    return rows


if __name__ == "__main__":
    for n in (1500, 3000):
        rows = make_rows(n)
        reps = 5
        best = min(timeit.repeat(lambda: drop_cross_source_duplicates(rows), number=1, repeat=reps))
        kept = len(drop_cross_source_duplicates(rows))
        print(f"n={n}: best of {reps} = {best * 1000:.1f} ms (kept {kept})")
