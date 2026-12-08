"""List, approve or decline premium requests from the app's /upgrade page.

    python scripts/premium_requests.py list [--status pending|approved|declined|all]
    python scripts/premium_requests.py approve <request_id>
    python scripts/premium_requests.py decline <request_id>

Approve sets the account's tier to premium (app_metadata and the athletes.tier mirror,
like PATCH /v1/admin/users/{id}) and marks the request approved. Decline only marks it;
the user can ask again. The app picks up the new tier the next time it refreshes the
session (on focus).

Two ways to reach the data:

* Direct (default): uses the backend's own code and settings, so run it with the backend's
  Python from the repo root, e.g. ``backend/.venv/Scripts/python scripts/premium_requests.py list``.
  SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY come from backend/.env (or the environment),
  so locally this is the local Supabase.
* Over the API: ``--api https://api.example.com`` (or ASTRAPHE_API_URL) with an admin's
  access token in ASTRAPHE_ADMIN_TOKEN (a user with app_metadata.is_admin = true). Calls
  GET /v1/admin/premium-requests and POST /v1/admin/premium-requests/{id}/approve|decline.
  Needs only the standard library.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent


def _print_rows(rows: list[dict]) -> None:
    if not rows:
        print("No requests.")
        return
    for r in rows:
        print(f"{r.get('id')}  {r.get('status'):<8}  {str(r.get('created_at'))[:19]}  {r.get('email') or '-'}")
        if r.get("note"):
            print(f"    note: {r['note']}")


# --- over the API ----------------------------------------------------------------------------

def _api(base: str, method: str, path: str) -> dict:
    token = os.environ.get("ASTRAPHE_ADMIN_TOKEN")
    if not token:
        sys.exit("Set ASTRAPHE_ADMIN_TOKEN to an admin user's access token.")
    req = urllib.request.Request(
        base.rstrip("/") + path, method=method, headers={"Authorization": f"Bearer {token}"}
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        try:
            detail = json.loads(e.read().decode()).get("detail")
        except Exception:  # noqa: BLE001
            detail = e.reason
        sys.exit(f"{e.code}: {detail}")


def run_api(base: str, args: argparse.Namespace) -> None:
    if args.cmd == "list":
        _print_rows(_api(base, "GET", f"/v1/admin/premium-requests?status={args.status}")["requests"])
        return
    out = _api(base, "POST", f"/v1/admin/premium-requests/{args.request_id}/{args.cmd}")
    _print_rows([out["request"]])


# --- direct ----------------------------------------------------------------------------------

def run_direct(args: argparse.Namespace) -> None:
    sys.path.insert(0, str(REPO / "backend"))
    from app.dependencies import get_admin_db  # noqa: E402
    from app.services import premium_requests as pr  # noqa: E402

    db = get_admin_db()
    if args.cmd == "list":
        _print_rows(pr.list_requests(db, None if args.status == "all" else args.status))
        return
    try:
        req, _user = pr.decide(db, args.request_id, args.cmd == "approve")
    except pr.PremiumRequestError as e:
        sys.exit(f"{e.status_code}: {e.detail}")
    _print_rows([req])
    if args.cmd == "approve":
        print("Tier set to premium.")


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--api", default=os.environ.get("ASTRAPHE_API_URL"), help="call the admin API at this base URL")
    sub = p.add_subparsers(dest="cmd", required=True)
    ls = sub.add_parser("list")
    ls.add_argument("--status", default="pending", choices=["pending", "approved", "declined", "all"])
    for name in ("approve", "decline"):
        sub.add_parser(name).add_argument("request_id")
    args = p.parse_args()
    if args.api:
        run_api(args.api, args)
    else:
        run_direct(args)


if __name__ == "__main__":
    main()
