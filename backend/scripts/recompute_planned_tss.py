"""
Recompute planned sessions' target TSS from their blocks (coach_tools.planned_tss).

The coach used to store planned TSS as the whole duration at one fixed IF per focus zone, and
never recomputed it when it edited a session, so stored values drifted from the blocks shown
(a 60-min 55% / 65% FTP ride showed 73 instead of ~39). Sessions whose value already matches
are left alone.

Strength / mobility sessions are recomputed too, at the athlete's own TSS per hour
(planned_tss_rates: median of their past sessions, 14/h without history), since their TSS
is heart-rate only.

Usage (from backend/):
  python scripts/recompute_planned_tss.py                 # dry run, all athletes
  python scripts/recompute_planned_tss.py --athlete-id <uuid>
  python scripts/recompute_planned_tss.py --apply
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.dependencies import get_admin_db  # noqa: E402
from app.services.coach_tools import consistent_plan_fields  # noqa: E402
from app.services.planned_tss_rates import gym_rate_for, is_gym_sport  # noqa: E402
from app.services.processing import _fetch_all_rows  # noqa: E402


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--athlete-id")
    ap.add_argument("--apply", action="store_true", help="write changes (default: dry run)")
    args = ap.parse_args()
    db = get_admin_db()

    def query():
        q = db.table("training_plans").select(
            "id,athlete_id,planned_date,title,sport,duration_min,primary_zone,target_tss,structure"
        )
        if args.athlete_id:
            q = q.eq("athlete_id", args.athlete_id)
        return q.order("planned_date")

    changes: dict[str, list[tuple[dict, int]]] = {}
    for r in _fetch_all_rows(query):
        blocks = [b for b in (r.get("structure") or []) if isinstance(b, dict) and (b.get("duration_minutes") or 0) > 0]
        gym = is_gym_sport(r.get("sport"))
        if not r.get("duration_min") or (not blocks and not gym):
            # No blocks: nothing better to compute from than the stored value (an imported
            # plan's own estimate), so it's kept rather than replaced by a zone default.
            continue
        rate = gym_rate_for(db, r["athlete_id"], r.get("sport"))
        _, new = consistent_plan_fields(
            r.get("structure") or [], r.get("duration_min"), r.get("primary_zone"), r.get("sport"), rate
        )
        if new != int(r.get("target_tss") or 0):
            changes.setdefault(r["athlete_id"], []).append((r, new))

    for aid, rows in changes.items():
        print(f"\n{aid}: {len(rows)} sessions, planned TSS {sum(int(r.get('target_tss') or 0) for r, _ in rows)} -> {sum(n for _, n in rows)}")
        for r, new in rows[-8:]:
            print(f"   {r['planned_date']} {r['title']!r} {r['duration_min']}m: {r.get('target_tss')} -> {new}")
        if args.apply:
            for r, new in rows:
                db.table("training_plans").update({"target_tss": new}).eq("id", r["id"]).execute()
            print("   applied")
    if not changes:
        print("nothing to change")
    elif not args.apply:
        print("\ndry run: nothing written (pass --apply)")


if __name__ == "__main__":
    main()
