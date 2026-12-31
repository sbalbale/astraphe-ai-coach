"""
One-time purge of Strava data after Strava was disabled (STRAVA_ENABLED=false).

Strava's API Agreement (in force 2026-06-01) bans AI use of Strava data (§5.3, §5.10),
MCP exposure (§5.16(b)), caching beyond 7 days (§6.2) and keeping data after
deauthorization (§7.4). Astraphe feeds workouts to an AI coach, so all Strava data goes.

What it does (rules in app/services/strava_purge.py):
  1. Revokes each athlete's Strava grant with Strava (best effort; --no-deauthorize skips).
  2. Deletes every `oauth_tokens` row with provider 'strava' and clears
     `athletes.strava_athlete_id`.
  3. Strava-only workouts: deleted, with their `activity_streams` / `activity_laps` rows
     (cascade) and their gzip stream object in the `activity-streams` bucket.
  4. Workouts another provider also recorded (Garmin, WHOOP, Intervals.icu, HealthKit,
     manual): kept; Strava columns, `raw_strava_payload` and Strava ids in `source_ids`
     cleared; Strava laps deleted; streams deleted unless Garmin / Intervals.icu could
     have written them (reported as "ambiguous_streams_kept"; --purge-ambiguous-streams
     deletes those too).
  5. Rebuilds each touched athlete's PMC and day strain (--skip-recompute skips).

Usage (from backend/, with the production .env / service-role key):
  python scripts/purge_strava_data.py --dry-run                     # counts only
  python scripts/purge_strava_data.py --apply [--athlete-id <uuid>]
Run it once after deploying with STRAVA_ENABLED=false. Re-running is safe (idempotent).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from dotenv import load_dotenv  # noqa: E402

load_dotenv(Path(__file__).resolve().parents[1] / ".env")

from app.services import strava_purge  # noqa: E402


def _strava_token_athletes(db, athlete_id: str | None) -> list[str]:
    q = db.table("oauth_tokens").select("athlete_id").eq("provider", "strava")
    if athlete_id:
        q = q.eq("athlete_id", athlete_id)
    return sorted({str(r["athlete_id"]) for r in (q.execute().data or []) if r.get("athlete_id")})


def _linked_athletes(db, athlete_id: str | None) -> list[str]:
    q = db.table("athletes").select("id").not_.is_("strava_athlete_id", "null")
    if athlete_id:
        q = q.eq("id", athlete_id)
    return sorted({str(r["id"]) for r in (q.execute().data or []) if r.get("id")})


async def _deauthorize(db, athlete_id: str) -> bool:
    """Revoke Astraphe's grant at Strava. Never raises."""
    try:
        import httpx

        from app.services.account_deletion import STRAVA_DEAUTHORIZE_URL
        from app.services.strava import get_valid_token

        token = await get_valid_token(athlete_id, db)
        if not token:
            return False
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.post(STRAVA_DEAUTHORIZE_URL, data={"access_token": token})
        return resp.status_code < 300
    except Exception as exc:  # noqa: BLE001
        print(f"  deauthorize failed for {athlete_id}: {type(exc).__name__}", file=sys.stderr)
        return False


def run(
    db,
    *,
    athlete_id: str | None = None,
    dry_run: bool = True,
    deauthorize: bool = True,
    purge_ambiguous_streams: bool = False,
    recompute: bool = True,
) -> strava_purge.PurgeReport:
    report = strava_purge.PurgeReport()
    athletes = sorted(set(_strava_token_athletes(db, athlete_id)) | set(_linked_athletes(db, athlete_id)))
    revoked = 0
    for aid in athletes:
        if deauthorize and not dry_run and asyncio.run(_deauthorize(db, aid)):
            revoked += 1
        report.add(strava_purge.purge_strava_link(db, aid, dry_run=dry_run))
    # One pass over every workout with a Strava trace, including athletes who unlinked
    # earlier (no token or link left).
    report.add(
        strava_purge.purge_strava_workouts(
            db, athlete_id=athlete_id, dry_run=dry_run, purge_ambiguous_streams=purge_ambiguous_streams
        )
    )
    if recompute and not dry_run:
        for aid in sorted(report.athletes):
            strava_purge.recompute_after_purge(db, aid)
    if deauthorize and not dry_run:
        print(f"Strava grants revoked: {revoked}/{len(athletes)}")
    return report


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true", help="count what would be deleted; change nothing")
    mode.add_argument("--apply", action="store_true", help="delete it")
    ap.add_argument("--athlete-id", help="limit to one athlete")
    ap.add_argument("--no-deauthorize", action="store_true", help="don't call Strava's deauthorize endpoint")
    ap.add_argument(
        "--purge-ambiguous-streams",
        action="store_true",
        help="also delete streams on merged workouts that Garmin / Intervals.icu may have written",
    )
    ap.add_argument("--skip-recompute", action="store_true", help="don't rebuild PMC / day strain")
    args = ap.parse_args(argv)

    from app.dependencies import get_admin_db

    report = run(
        get_admin_db(),
        athlete_id=args.athlete_id,
        dry_run=args.dry_run,
        deauthorize=not args.no_deauthorize,
        purge_ambiguous_streams=args.purge_ambiguous_streams,
        recompute=not args.skip_recompute,
    )
    print(("DRY RUN — nothing changed\n" if args.dry_run else "") + json.dumps(report.as_dict(), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
