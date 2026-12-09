"""
Fix planned sessions whose interval sets were saved as N x (the whole set).

The plan reader gave an interval set's whole length as one rep's `minutes` (17x100 swim =
38 min, repeat 17), plan_import expanded it as 17 x 38 min, and schedule_workout capped the
session at 600 min while keeping every block: a 60-min swim saved as 600 min, 660 min of
blocks and ~1000 TSS. This finds future planned / modified sessions whose blocks add up to
more than 300 min or more than 1.5x the stored duration, reads each expanded set
("Work 1/17" .. "Work 17/17") as the set's total (minutes / reps per rep, the rule
plan_import.check_sessions now applies), and recomputes duration, TSS and the notes'
Prescription table from the new blocks. Sessions that are still over 300 min after that are
reported and left alone.

Usage (from backend/):
  python scripts/fix_inflated_plan_sessions.py                 # dry run, all athletes
  python scripts/fix_inflated_plan_sessions.py --athlete-id <uuid>
  python scripts/fix_inflated_plan_sessions.py --apply
"""

from __future__ import annotations

import argparse
import re
import sys
from datetime import date
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.dependencies import get_admin_db  # noqa: E402
from app.services.coach_tools import blocks_total_minutes, consistent_plan_fields, with_prescription_table  # noqa: E402
from app.services.planned_tss_rates import gym_rate_for  # noqa: E402
from app.services.processing import _fetch_all_rows  # noqa: E402

LONG_MINUTES = 300
RATIO = 1.5
_WORK_REP = re.compile(r"^work\s+(\d+)\s*/\s*(\d+)$", re.IGNORECASE)


def _total(structure: list[dict]) -> float:
    return sum(float(b.get("duration_minutes") or 0) for b in structure if isinstance(b, dict))


def is_inflated(row: dict[str, Any]) -> bool:
    structure = row.get("structure") if isinstance(row.get("structure"), list) else []
    total = _total(structure)
    stored = float(row.get("duration_min") or 0)
    return total > LONG_MINUTES or (stored > 0 and total > RATIO * stored)


def rescale_sets(structure: list[dict]) -> list[dict]:
    """Every expanded set's reps ("Work i/N", N > 1) at minutes / N; other blocks unchanged."""
    out: list[dict] = []
    for b in structure:
        if not isinstance(b, dict):
            continue
        m = _WORK_REP.match(str(b.get("name") or "").strip())
        reps = int(m.group(2)) if m else 1
        mins = float(b.get("duration_minutes") or 0)
        if reps > 1 and mins > 0:
            per = round(mins / reps, 2)
            b = {**b, "duration_minutes": int(per) if per.is_integer() else per}
        out.append(b)
    return out


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--athlete-id")
    ap.add_argument("--apply", action="store_true", help="write changes (default: dry run)")
    ap.add_argument("--since", help="first planned date to check, yyyy-mm-dd (default: today)")
    args = ap.parse_args()
    db = get_admin_db()
    today = args.since or date.today().isoformat()

    def query():
        q = (
            db.table("training_plans")
            .select("id,athlete_id,planned_date,title,sport,status,duration_min,primary_zone,target_tss,structure,description")
            .in_("status", ["planned", "modified"])
            .gte("planned_date", today)
        )
        if args.athlete_id:
            q = q.eq("athlete_id", args.athlete_id)
        return q.order("planned_date")

    fixes: list[tuple[dict, dict]] = []
    left: list[dict] = []
    for r in _fetch_all_rows(query):
        if not is_inflated(r):
            continue
        new_structure = rescale_sets(r.get("structure") or [])
        if not blocks_total_minutes(new_structure) or _total(new_structure) > LONG_MINUTES:
            left.append(r)
            continue
        sport = r.get("sport")
        duration, tss = consistent_plan_fields(
            new_structure, r.get("duration_min"), r.get("primary_zone"), sport, gym_rate_for(db, r["athlete_id"], sport)
        )
        fixes.append((r, {
            "structure": new_structure,
            "duration_min": duration,
            "target_tss": tss,
            "description": with_prescription_table(r.get("description"), new_structure),
        }))

    print(f"{len(fixes)} sessions to fix, {len(left)} still too long after rescaling (left alone)")
    for r, u in fixes:
        print(
            f"  {r['planned_date']} {r['sport']:<6} {r['title']!r}: blocks {_total(r.get('structure') or []):.0f}m, "
            f"{r.get('duration_min')}m / {r.get('target_tss')} TSS -> {u['duration_min']}m / {u['target_tss']} TSS"
        )
    for r in left:
        print(f"  LEFT {r['planned_date']} {r['sport']} {r['title']!r}: {r.get('duration_min')}m, blocks {_total(r.get('structure') or []):.0f}m")
    if fixes:
        print(
            f"total: {sum(int(r.get('duration_min') or 0) for r, _ in fixes)} min / "
            f"{sum(int(r.get('target_tss') or 0) for r, _ in fixes)} TSS -> "
            f"{sum(u['duration_min'] for _, u in fixes)} min / {sum(u['target_tss'] for _, u in fixes)} TSS"
        )
    if args.apply:
        for r, u in fixes:
            db.table("training_plans").update(u).eq("id", r["id"]).eq("athlete_id", r["athlete_id"]).execute()
        print("applied")
    elif fixes:
        print("dry run: nothing written (pass --apply)")


if __name__ == "__main__":
    main()
