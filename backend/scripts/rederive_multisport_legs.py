"""
One-off: give each stored Garmin multisport leg its own stream, laps and heart-rate zones.

Garmin's FIT download for a multisport leg returns the whole multisport file, so every leg was
stored with the full session's stream, laps and zones (e.g. a run / bike / run brick: three
legs with the same 68 878-byte stream and the same zones). The sync now downloads the parent
once and stores each leg's slice (garmin.multisport_leg_streams); this re-derives legs stored
before that.

Legs are found without the Garmin API: Garmin workouts of one athlete on one day whose stored
streams have the same byte size. --apply downloads the file once per group (through the first
leg's id, which returns the whole multisport file), checks it has several FIT sessions, then
per leg stores the slice for its start + duration, its laps, and zones / strain from the slice.
Then run scripts/reprocess_athlete_data.py <athlete_id> so TSS follows the new zones.

Needs the athlete's Garmin session (oauth_tokens) and GARMIN token key in .env. One download
per group, paced; stops on a Garmin rate limit.

Usage (from backend/):
  python scripts/rederive_multisport_legs.py                      # dry run: list the groups
  python scripts/rederive_multisport_legs.py --apply [--athlete-id <uuid>]
"""

from __future__ import annotations

import argparse
import sys
import time
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from dotenv import load_dotenv  # noqa: E402

load_dotenv(Path(__file__).resolve().parents[1] / ".env")

from app.dependencies import get_admin_db  # noqa: E402
from app.services import garmin  # noqa: E402
from app.services.processing import _fetch_all_rows  # noqa: E402


def _ts(v: str) -> datetime:
    dt = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def leg_groups(db, athlete_id: str | None) -> list[list[dict]]:
    """Garmin workouts sharing one stream blob (same athlete, UTC day and byte size)."""
    def q():
        b = (
            db.table("workouts")
            .select("id,athlete_id,garmin_activity_id,sport,started_at,duration_seconds")
            .not_.is_("garmin_activity_id", "null")
            .order("started_at")
        )
        return b.eq("athlete_id", athlete_id) if athlete_id else b

    workouts = {w["id"]: w for w in _fetch_all_rows(q)}
    sizes: dict[str, int] = {}
    ids = list(workouts)
    for i in range(0, len(ids), 200):
        res = (
            db.table("activity_streams")
            .select("workout_id,byte_size")
            .in_("workout_id", ids[i:i + 200])
            .execute()
        )
        for r in res.data or []:
            if r.get("byte_size"):
                sizes[r["workout_id"]] = int(r["byte_size"])
    groups: dict[tuple, list[dict]] = defaultdict(list)
    for wid, size in sizes.items():
        w = workouts[wid]
        groups[(w["athlete_id"], str(w["started_at"])[:10], size)].append(w)
    return [sorted(g, key=lambda w: w["started_at"]) for g in groups.values() if len(g) > 1]


def rederive(db, client, legs: list[dict]) -> int:
    parsed = garmin.download_and_parse_fit_file(client, legs[0]["garmin_activity_id"])
    if not parsed or len(parsed.get("sessions") or []) < 2:
        print("    not a multisport file (fewer than 2 sessions): skipped")
        return 0
    done = 0
    for w in legs:
        streams, laps = garmin.multisport_leg_streams(parsed, _ts(w["started_at"]), w.get("duration_seconds"))
        if not streams:
            print(f"    leg {w['garmin_activity_id']}: no records in its window, left as is")
            continue
        athlete_id = w["athlete_id"]
        garmin._upsert_activity_streams(db, w["id"], athlete_id, streams)
        if laps:
            garmin._persist_activity_laps(db, w["id"], athlete_id, laps)
        # Zones / strain from the slice; TSS 0 first so the zones' heart-rate TSS replaces the
        # one scored from the whole file (power / pace TSS comes back with reprocess_athlete_data).
        db.table("workouts").update({"tss": 0}).eq("id", w["id"]).execute()
        garmin._update_workout_hr_zones_from_streams(
            db, w["id"], athlete_id, streams, duration_seconds=w.get("duration_seconds"), sport=w.get("sport")
        )
        print(f"    leg {w['garmin_activity_id']} {w['sport']}: {len(streams.get('time') or [])} records, {len(laps)} laps")
        done += 1
    return done


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--athlete-id")
    ap.add_argument("--apply", action="store_true", help="download and re-derive (default: dry run)")
    ap.add_argument("--legs", help="comma-separated Garmin activity ids of one multisport's legs "
                    "(instead of finding groups by stream size, e.g. to run a group again)")
    args = ap.parse_args()

    db = get_admin_db()
    if args.legs:
        # garmin_activity_id is only unique per athlete, and users can write it on their own
        # rows: without the athlete filter another account's row could receive this file's data.
        if not args.athlete_id:
            ap.error("--legs needs --athlete-id")
        ids = [int(x) for x in args.legs.split(",") if x.strip()]
        res = (
            db.table("workouts")
            .select("id,athlete_id,garmin_activity_id,sport,started_at,duration_seconds")
            .eq("athlete_id", args.athlete_id)
            .in_("garmin_activity_id", ids)
            .order("started_at")
            .execute()
        )
        rows = list(res.data or [])
        if len({r["athlete_id"] for r in rows}) > 1:
            raise SystemExit("legs belong to more than one athlete: refusing")
        groups = [rows] if rows else []
    else:
        groups = leg_groups(db, args.athlete_id)
    clients: dict[str, object] = {}
    fixed, athletes = 0, set()
    for legs in groups:
        a = legs[0]["athlete_id"]
        print(f"athlete {a} {str(legs[0]['started_at'])[:10]}: "
              + ", ".join(f"{w['garmin_activity_id']}:{w['sport']}" for w in legs))
        if not args.apply:
            continue
        if a not in clients:
            clients[a] = garmin.get_client_for_athlete(a, db)
        if clients[a] is None:
            print("    no Garmin session for this athlete: skipped")
            continue
        try:
            n = rederive(db, clients[a], legs)
        except garmin.GarminRateLimitedError as exc:
            print(f"    Garmin rate limit ({exc}): stopping; re-run later")
            break
        fixed += n
        if n:
            athletes.add(a)
        time.sleep(garmin.GARMIN_REQUEST_GAP_S)
    print(f"\n{len(groups)} multisport groups; {'re-derived ' + str(fixed) + ' legs' if args.apply else 'dry run'}")
    if athletes:
        print("then: " + " ; ".join(f"python scripts/reprocess_athlete_data.py {a}" for a in athletes))


if __name__ == "__main__":
    main()
