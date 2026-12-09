"""
One-off: delete the Intervals.icu "Strava stub" workouts.

Intervals.icu lists activities it imported from Strava but won't share over its API as stubs:
a numeric id, only start_date_local and a _note. The Intervals sync stored each one as a
0-second "other" workout with the local start read as UTC (hours off). The sync now skips them
(intervals_icu._map_activity_to_workout_payload); Strava's own sync stores the real activity.

Matches: source = 'intervals_icu', duration 0 / null, numeric external_id (real Intervals ids
start with "i"). Their streams / laps cascade; a plan linked to one is unlinked (FK set null).

Usage (from backend/):
  python scripts/delete_intervals_strava_stubs.py                  # dry run
  python scripts/delete_intervals_strava_stubs.py --apply [--athlete-id <uuid>]
Then for each athlete listed: python scripts/reprocess_athlete_data.py <athlete_id>
"""

from __future__ import annotations

import argparse
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from dotenv import load_dotenv  # noqa: E402

load_dotenv(Path(__file__).resolve().parents[1] / ".env")

from app.dependencies import get_admin_db  # noqa: E402
from app.services.processing import _fetch_all_rows  # noqa: E402


def stubs(db, athlete_id: str | None) -> list[dict]:
    def q():
        b = (
            db.table("workouts")
            .select("id,athlete_id,external_id,started_at,duration_seconds,sport")
            .eq("source", "intervals_icu")
            .order("started_at")
        )
        return b.eq("athlete_id", athlete_id) if athlete_id else b

    rows = _fetch_all_rows(q)
    return [
        r for r in rows
        if not r.get("duration_seconds") and str(r.get("external_id") or "").isdigit()
    ]


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--athlete-id")
    ap.add_argument("--apply", action="store_true", help="delete them (default: dry run)")
    args = ap.parse_args()

    db = get_admin_db()
    rows = stubs(db, args.athlete_id)
    per_athlete = Counter(r["athlete_id"] for r in rows)
    for athlete_id, n in per_athlete.items():
        print(f"athlete {athlete_id}: {n} stub workouts")
    if args.apply:
        for r in rows:
            db.table("workouts").delete().eq("id", r["id"]).eq("source", "intervals_icu").execute()
    print(f"{'deleted' if args.apply else 'would delete'} {len(rows)} workouts")
    if per_athlete:
        print("then: " + " ; ".join(f"python scripts/reprocess_athlete_data.py {a}" for a in per_athlete))


if __name__ == "__main__":
    main()
