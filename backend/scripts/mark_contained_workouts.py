"""
One-off: mark existing workouts that lie inside another source's workout (workouts.duplicate_of,
migration 20261209150100), so TSS / strain sums count the session once.

New syncs do this at ingest (processing._find_or_create_canonical_workout_sync). Before that,
a WHOOP session covering an hour with Strava / Intervals pieces inside it counted every piece on
top, and a paused Garmin ride (timer time) inside the same ride from Strava / WHOOP (elapsed
time) was stored and counted twice; so was an exact Garmin + WHOOP pair.

Rule (as at ingest): two workouts from different sources (heart-rate detections and 0-second
rows aside) overlapping by >= 80% of the shorter one. The shorter one gets duplicate_of = the
longer one (equal length: the lower-priority source is marked). When they're one session (same
sport, starts within 60 s), the lower-priority source is marked whatever the lengths, so a
paused Garmin ride keeps its FIT data in the sums over Strava's / WHOOP's copy. Rows already
marked are left alone. Nothing is deleted; set duplicate_of back to null to undo.

Afterwards rebuild each affected athlete's TSS history and day strain:
  python scripts/reprocess_athlete_data.py <athlete_id>

Usage (from backend/):
  python scripts/mark_contained_workouts.py                     # dry run, all athletes
  python scripts/mark_contained_workouts.py --athlete-id <uuid>
  python scripts/mark_contained_workouts.py --apply [--athlete-id <uuid>]
"""

from __future__ import annotations

import argparse
import sys
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from dotenv import load_dotenv  # noqa: E402

load_dotenv(Path(__file__).resolve().parents[1] / ".env")

from app.dependencies import get_admin_db  # noqa: E402
from app.services.processing import (  # noqa: E402
    CONTAINED_SHARE,
    HR_DETECTED_SOURCE,
    SAME_START_SECONDS,
    SOURCE_PRIORITY,
    _fetch_all_rows,
)


def _ts(v: str) -> datetime:
    dt = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _rank(source: str | None) -> int:
    return SOURCE_PRIORITY.index(source) if source in SOURCE_PRIORITY else len(SOURCE_PRIORITY)


def contained_pairs(rows: list[dict]) -> list[tuple[dict, dict]]:
    """(piece, container) for one athlete's workouts; each piece once, with its longest container."""
    spans = []
    for r in rows:
        if r.get("source") == HR_DETECTED_SOURCE or not r.get("duration_seconds") or r.get("duplicate_of"):
            continue
        start = _ts(r["started_at"])
        spans.append((r, start, start + timedelta(seconds=int(r["duration_seconds"]))))
    spans.sort(key=lambda s: s[1])
    out = []
    for small, s0, s1 in spans:
        sdur = (s1 - s0).total_seconds()
        best = None
        for big, b0, b1 in spans:
            if big is small or big.get("source") == small.get("source"):
                continue
            if b0 >= s1 or b1 <= s0:
                continue
            bdur = (b1 - b0).total_seconds()
            overlap = (min(s1, b1) - max(s0, b0)).total_seconds()
            if overlap < CONTAINED_SHARE * min(sdur, bdur):
                continue
            small_kept = _rank(small.get("source")) < _rank(big.get("source"))
            if small.get("sport") == big.get("sport") and abs((s0 - b0).total_seconds()) <= SAME_START_SECONDS:
                # One session from two providers (a paused Garmin ride is shorter than the same
                # ride from Strava): the higher-priority source's row is kept, whatever the lengths.
                if small_kept:
                    continue
            elif bdur < sdur or (bdur == sdur and small_kept):
                continue  # otherwise the longer one holds the shorter
            if best is None or bdur > best[1]:
                best = (big, bdur)
        if best is not None:
            out.append((small, best[0]))
    return out


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--athlete-id")
    ap.add_argument("--apply", action="store_true", help="write duplicate_of (default: dry run)")
    args = ap.parse_args()

    db = get_admin_db()
    q = lambda: (  # noqa: E731
        db.table("workouts")
        .select("id,athlete_id,source,sport,started_at,duration_seconds,distance_m,tss,duplicate_of")
        .order("started_at")
    )
    rows = _fetch_all_rows(lambda: q().eq("athlete_id", args.athlete_id)) if args.athlete_id else _fetch_all_rows(q)
    by_athlete: dict[str, list[dict]] = defaultdict(list)
    for r in rows:
        by_athlete[r["athlete_id"]].append(r)

    total, total_tss, affected = 0, 0.0, []
    for athlete_id, ws in by_athlete.items():
        pairs = contained_pairs(ws)
        if not pairs:
            continue
        affected.append(athlete_id)
        tss = sum(float(p.get("tss") or 0) for p, _ in pairs)
        total += len(pairs)
        total_tss += tss
        print(f"athlete {athlete_id}: {len(pairs)} contained workouts, {tss:.0f} TSS no longer counted twice")
        for piece, container in pairs:
            print(
                f"  {piece['started_at']} {piece['source']:<13} {piece['sport']:<8} {piece['duration_seconds']:>6}s"
                f"  -> counted in  {container['started_at']} {container['source']:<13} {container['sport']:<8}"
                f" {container['duration_seconds']:>6}s"
            )
            if args.apply:
                db.table("workouts").update({"duplicate_of": container["id"]}).eq("id", piece["id"]).execute()

    print(f"\n{'marked' if args.apply else 'would mark'} {total} workouts ({total_tss:.0f} TSS) "
          f"for {len(affected)} athletes")
    if affected:
        print("then: " + " ; ".join(f"python scripts/reprocess_athlete_data.py {a}" for a in affected))


if __name__ == "__main__":
    main()
