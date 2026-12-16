"""Upgrading without a payment provider: the one free trial, premium requests, admin decisions.

The /upgrade page calls the account router; the admin decides through the admin router
or scripts/premium_requests.py. All of them use these functions, so when a payment
provider arrives only the entry points change.
"""

from __future__ import annotations

import asyncio
import html
import logging
from datetime import datetime, timezone
from typing import Any, Optional

from app.services.resend_service import send_admin_email
from app.services.tiers import (
    has_premium_access,
    new_trial_ends_at,
    stored_tier,
    trial_ends_at,
    trial_used,
    user_effective_tier,
)

logger = logging.getLogger(__name__)

TABLE = "premium_requests"
COLUMNS = "id,user_id,athlete_id,email,note,status,created_at,decided_at,decided_by"
STATUSES = ("pending", "approved", "declined")
NOTE_MAX = 500


class PremiumRequestError(Exception):
    """A request that can't be made or decided; status_code is the HTTP status to return."""

    def __init__(self, status_code: int, detail: str):
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


def _user_of(res: Any) -> Any:
    return getattr(res, "user", None) or res


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def public_request(row: Optional[dict]) -> Optional[dict]:
    """What the user sees of their own request."""
    if not row:
        return None
    return {k: row.get(k) for k in ("id", "status", "note", "created_at", "decided_at")}


def tier_summary(user: Any) -> dict:
    """tier (effective), trial_ends_at (only while on a trial) and trial_eligible."""
    meta = getattr(user, "app_metadata", None) or {}
    tier = user_effective_tier(user)
    ends = trial_ends_at(meta, getattr(user, "created_at", None)) if tier == "trial" else None
    return {
        "tier": tier,
        "trial_ends_at": ends.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if ends else None,
        "trial_eligible": tier == "free" and not trial_used(meta),
    }


# --- trial -----------------------------------------------------------------------------------

def start_trial(admin_db: Any, user: Any) -> dict:
    """Start the account's one free trial. Idempotent while the trial is active.
    Returns tier_summary plus started (False when it was already running)."""
    meta = getattr(user, "app_metadata", None) or {}
    tier = user_effective_tier(user)
    if tier == "premium":
        raise PremiumRequestError(409, "You already have Premium.")
    if tier == "trial":
        return {**tier_summary(user), "started": False}
    if trial_used(meta):
        raise PremiumRequestError(409, "Your free trial has already been used.")

    ends = new_trial_ends_at()
    res = admin_db.auth.admin.update_user_by_id(
        user.id, {"app_metadata": {"tier": "trial", "trial_ends_at": ends, "trial_used": True}}
    )
    try:
        admin_db.table("athletes").update({"tier": "trial"}).eq("user_id", user.id).execute()
    except Exception as e:  # noqa: BLE001 - only a mirror; app_metadata is the source of truth
        logger.warning("trial start: athletes.tier sync failed user_id=%s: %s", user.id, e, exc_info=True)
    try:  # a write-back of an earlier expiry must not undo the new trial
        from app.dependencies import _trial_expiry_written

        _trial_expiry_written.discard(user.id)
    except Exception:  # noqa: BLE001 - expected: in-process cache only, best effort
        logger.debug("trial start: clearing trial-expiry marker failed", exc_info=True)
    updated = _user_of(res)
    if getattr(updated, "app_metadata", None) is None:
        updated = user
    summary = tier_summary(updated)
    if summary["tier"] != "trial":  # the admin response didn't carry the new metadata
        summary = {"tier": "trial", "trial_ends_at": ends, "trial_eligible": False}
    return {**summary, "started": True}


# --- requests --------------------------------------------------------------------------------

def latest_request(admin_db: Any, user_id: str) -> Optional[dict]:
    rows = (
        admin_db.table(TABLE)
        .select(COLUMNS)
        .eq("user_id", user_id)
        .order("created_at", desc=True)
        .limit(1)
        .execute()
    ).data or []
    return rows[0] if rows else None


def _pending_request(admin_db: Any, user_id: str) -> Optional[dict]:
    rows = (
        admin_db.table(TABLE).select(COLUMNS).eq("user_id", user_id).eq("status", "pending").limit(1).execute()
    ).data or []
    return rows[0] if rows else None


def create_request(
    admin_db: Any, user: Any, athlete_id: Optional[str], note: Optional[str]
) -> tuple[dict, bool]:
    """(request row, created). One pending request per account: a repeat returns it."""
    if has_premium_access(user_effective_tier(user)):
        raise PremiumRequestError(409, "You already have Premium access.")
    existing = _pending_request(admin_db, user.id)
    if existing:
        return existing, False
    note = (note or "").strip()[:NOTE_MAX] or None
    row = {
        "user_id": user.id,
        "athlete_id": athlete_id,
        "email": getattr(user, "email", None),
        "note": note,
        "status": "pending",
    }
    try:
        res = admin_db.table(TABLE).insert(row).execute()
    except Exception as e:  # noqa: BLE001
        # Two requests at once: the unique pending index lets one through.
        existing = _pending_request(admin_db, user.id)
        if existing:
            logger.info("premium request insert raced an existing pending request user_id=%s: %r", user.id, e)
            return existing, False
        raise e
    data = res.data or []
    return (data[0] if data else row), True


def list_requests(admin_db: Any, status: Optional[str] = "pending", limit: int = 100) -> list[dict]:
    q = admin_db.table(TABLE).select(COLUMNS)
    if status:
        q = q.eq("status", status)
    return (q.order("created_at", desc=True).limit(max(1, min(limit, 500))).execute()).data or []


def set_user_tier(admin_db: Any, user_id: str, tier: str) -> Any:
    """Set app_metadata.tier (a trial gets a fresh 14 days) and the athletes.tier mirror.
    Returns the updated GoTrue user."""
    update: dict = {"tier": tier}
    if tier == "trial":
        update["trial_ends_at"] = new_trial_ends_at()
        update["trial_used"] = True
    res = admin_db.auth.admin.update_user_by_id(user_id, {"app_metadata": update})
    try:
        admin_db.table("athletes").update({"tier": tier}).eq("user_id", user_id).execute()
    except Exception as e:  # noqa: BLE001
        logger.warning("athletes.tier sync failed for %s: %s", user_id, e, exc_info=True)
    return _user_of(res)


def decide(admin_db: Any, request_id: str, approve: bool, admin_user_id: Optional[str] = None) -> tuple[dict, Any]:
    """Approve (tier -> premium) or decline a pending request. Returns (request, user or None)."""
    rows = (admin_db.table(TABLE).select(COLUMNS).eq("id", request_id).limit(1).execute()).data or []
    if not rows:
        raise PremiumRequestError(404, "Request not found")
    req = rows[0]
    if req.get("status") != "pending":
        raise PremiumRequestError(409, f"Request already {req.get('status')}")
    user = set_user_tier(admin_db, req["user_id"], "premium") if approve else None
    patch = {"status": "approved" if approve else "declined", "decided_at": _now_iso(), "decided_by": admin_user_id}
    res = admin_db.table(TABLE).update(patch).eq("id", request_id).eq("status", "pending").execute()
    data = res.data or []
    return (data[0] if data else {**req, **patch}), user


# --- admin email -----------------------------------------------------------------------------

def _trial_history(meta: dict, created_at: Any) -> str:
    tier = stored_tier(meta)
    if not trial_used(meta):
        return "never had a trial"
    ends = trial_ends_at(meta, created_at)
    when = ends.strftime("%Y-%m-%d") if ends else "unknown date"
    if ends and ends > datetime.now(timezone.utc):
        return f"on a trial until {when}" if tier == "trial" else f"had a trial, ended early (was due {when})"
    return f"trial ended {when}"


def admin_email(req: dict, user: Any, display_name: Optional[str]) -> tuple[str, str, str]:
    """(subject, text, html) for a new request."""
    meta = getattr(user, "app_metadata", None) or {}
    email = req.get("email") or getattr(user, "email", None) or "unknown"
    tier = user_effective_tier(user)
    history = _trial_history(meta, getattr(user, "created_at", None))
    note = req.get("note") or ""
    rid = str(req.get("id") or "")
    approve_cmd = f"python scripts/premium_requests.py approve {rid}"
    decline_cmd = f"python scripts/premium_requests.py decline {rid}"
    fields = [
        ("Account", email),
        ("Name", display_name or "-"),
        ("Tier", tier),
        ("Trial", history),
        ("Requested", str(req.get("created_at") or _now_iso())),
        ("Request id", rid),
    ]
    subject = f"Premium request from {email}"
    text = "\n".join(
        [f"{k}: {v}" for k, v in fields]
        + ["", "Note:", note or "(none)", "", "Approve:", approve_cmd, "", "Decline:", decline_cmd]
    )
    e = html.escape
    rows = "".join(
        f'<tr><td style="padding:4px 16px 4px 0;color:rgba(237,235,230,0.5);font-size:13px;vertical-align:top;">{e(k)}</td>'
        f'<td style="padding:4px 0;color:#EDEBE6;font-size:14px;">{e(str(v))}</td></tr>'
        for k, v in fields
    )
    note_html = (
        f'<p style="margin:0;font-size:14px;line-height:1.6;color:#EDEBE6;white-space:pre-wrap;">{e(note)}</p>'
        if note
        else '<p style="margin:0;font-size:14px;color:rgba(237,235,230,0.5);">No note.</p>'
    )
    code = (
        "display:block;margin:4px 0 12px;padding:8px 12px;background-color:#0E0E10;border-radius:6px;"
        "font-family:ui-monospace,Menlo,Consolas,monospace;font-size:12px;color:#EDEBE6;word-break:break-all;"
    )
    body_html = f"""<!DOCTYPE html>
<html lang="en">
<body style="margin:0;padding:0;background-color:#0E0E10;font-family:system-ui,-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;">
  <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="background-color:#0E0E10;padding:40px 16px;">
    <tr><td align="center">
      <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="max-width:600px;background-color:#141416;border:1px solid rgba(255,255,255,0.08);border-radius:12px;padding:32px;">
        <tr><td>
          <h1 style="margin:0 0 20px;font-size:20px;font-weight:500;color:#EDEBE6;line-height:1.3;">Premium request</h1>
          <table role="presentation" cellspacing="0" cellpadding="0" style="margin:0 0 20px;">{rows}</table>
          <p style="margin:0 0 6px;font-size:13px;color:rgba(237,235,230,0.5);">Note</p>
          {note_html}
          <p style="margin:24px 0 0;font-size:13px;color:rgba(237,235,230,0.5);">Approve</p>
          <code style="{code}">{e(approve_cmd)}</code>
          <p style="margin:0;font-size:13px;color:rgba(237,235,230,0.5);">Decline</p>
          <code style="{code}">{e(decline_cmd)}</code>
        </td></tr>
      </table>
    </td></tr>
  </table>
</body>
</html>"""
    return subject, text, body_html


async def notify_admin_of_request(admin_db: Any, req: dict, user: Any) -> None:
    """Email the admin about a new request. Never raises."""
    try:
        display_name = None
        try:
            res = await asyncio.to_thread(
                admin_db.table("athletes").select("display_name").eq("user_id", user.id).limit(1).execute
            )
            rows = res.data or []
            display_name = rows[0].get("display_name") if rows else None
        except Exception:  # noqa: BLE001 - expected: the email works without a name
            logger.debug("premium request email: display_name lookup failed", exc_info=True)
        subject, text, body_html = admin_email(req, user, display_name)
        await send_admin_email(subject, text, body_html)
    except Exception as e:  # noqa: BLE001
        logger.warning("premium request email failed id=%s: %s", req.get("id"), e, exc_info=True)
