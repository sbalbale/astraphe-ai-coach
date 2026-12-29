"""Benchmark the PMC (tss_history) rebuild against an in-memory database.

Run from backend/:
  python scripts/benchmark_pmc_rebuild.py

3 years of daily workouts (with cross-source twins), then the TSS of the workouts 5 days
ago is edited. Compares a full rebuild with the incremental one the edit path runs
(``recalculate_tss_history(since=...)``): rows read, rows upserted, median wall time. A full
rebuild before row diffing upserted every day of the history (``history_days``).
"""

from __future__ import annotations

import logging
import random
import statistics
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(BACKEND), str(BACKEND / "tests")]
logging.disable(logging.CRITICAL)

import test_pmc_incremental as fake  # noqa: E402  (FakeDb + random histories)

from app.services import processing  # noqa: E402

RUNS = 20


def main() -> None:
    rng = random.Random(1)
    today = datetime.now(timezone.utc).date()
    workouts = fake._random_workouts(rng, today, 3 * 365)
    target = (today - timedelta(days=5)).isoformat()
    edited = [i for i, w in enumerate(workouts) if w["started_at"][:10] == target]

    def setup():
        db = fake.FakeDb(workouts)
        processing._recalculate_tss_history("a1", db)
        for i in edited:  # every row that day, so the edit counts whichever twin dedup keeps
            db.tables["workouts"][i]["tss"] = round((db.tables["workouts"][i]["tss"] or 0) + 40, 2)
        db.rows_read = db.upserted = 0
        return db

    print(f"workouts={len(workouts)} history_days={len(setup().tables['tss_history'])}")
    for label, since_for in (
        ("full rebuild", lambda db: None),
        ("incremental (since)", lambda db: processing.pmc_since_for_instants(db.tables["workouts"][edited[0]]["started_at"])),
    ):
        times = []
        for _ in range(RUNS):
            db = setup()
            since = since_for(db)
            t = time.perf_counter()
            processing._recalculate_tss_history("a1", db, since=since)
            times.append(time.perf_counter() - t)
        print(
            f"{label:22s} rows_read={db.rows_read:5d} rows_upserted={db.upserted:5d} "
            f"median_ms={statistics.median(times) * 1000:.1f}"
        )


if __name__ == "__main__":
    main()
