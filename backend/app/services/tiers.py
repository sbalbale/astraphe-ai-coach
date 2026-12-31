"""Account tiers and the new-user trial."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any

logger = logging.getLogger(__name__)

TRIAL_DAYS = 14


def _parse_ts(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str) and value.strip():
        try:
            dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:  # expected: unparseable timestamp reads as unset
            return None
    else:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def trial_ends_at(app_meta: dict | None, created_at: Any = None) -> datetime | None:
    """When a trial ends: app_metadata.trial_ends_at, else TRIAL_DAYS after signup."""
    explicit = _parse_ts((app_meta or {}).get("trial_ends_at"))
    if explicit is not None:
        return explicit
    created = _parse_ts(created_at)
    return created + timedelta(days=TRIAL_DAYS) if created else None


def effective_tier(tier: str, app_meta: dict | None, created_at: Any = None, now: datetime | None = None) -> str:
    """A trial past its end date is free. A trial with no known end is kept."""
    if tier != "trial":
        return tier
    ends = trial_ends_at(app_meta, created_at)
    if ends is not None and (now or datetime.now(timezone.utc)) >= ends:
        return "free"
    return tier


def new_trial_ends_at(now: datetime | None = None) -> str:
    end = (now or datetime.now(timezone.utc)) + timedelta(days=TRIAL_DAYS)
    return end.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def persist_trial_expiry(admin_db: Any, user_id: str) -> None:
    """Write the downgrade back (auth app_metadata and athletes.tier), so the app's
    session and admin views show free too. Idempotent; errors are the caller's to log.
    Re-reads the user first: if the tier is no longer 'trial' (a subscription or an admin
    made it premium meanwhile), nothing is written, so that change isn't overwritten."""
    try:
        got = admin_db.auth.admin.get_user_by_id(user_id)
        fresh = getattr(getattr(got, "user", None) or got, "app_metadata", None)
    except Exception:  # noqa: BLE001 - expected: fall back to the unconditional write
        logger.debug("trial expiry: fresh user read failed user_id=%s", user_id, exc_info=True)
        fresh = None
    if isinstance(fresh, dict) and stored_tier(fresh) != "trial":
        return
    admin_db.auth.admin.update_user_by_id(user_id, {"app_metadata": {"tier": "free"}})
    admin_db.table("athletes").update({"tier": "free"}).eq("user_id", user_id).execute()


PREMIUM_ACCESS_TIERS = frozenset({"trial", "premium"})


def has_premium_access(tier: str | None) -> bool:
    """Premium features (coach, plan, AI analysis) are open to premium and to an active trial.
    Pass the effective tier, so an expired trial is already free."""
    return (tier or "") in PREMIUM_ACCESS_TIERS


def trial_used(app_meta: dict | None) -> bool:
    """True once the account has had a trial: the signup trial included (the signup trigger
    stores trial_ends_at and trial_used), or any tier=trial with an end date."""
    meta = app_meta or {}
    if meta.get("trial_used") is True:
        return True
    if meta.get("trial_ends_at"):
        return True
    return str(meta.get("tier") or "").strip().lower() == "trial"


def stored_tier(app_meta: dict | None) -> str:
    raw = str((app_meta or {}).get("tier") or "free").strip().lower()
    return raw if raw in ("free", "trial", "premium") else "free"


def user_effective_tier(user: Any) -> str:
    """Effective tier of a GoTrue user object (app_metadata only; never user_metadata)."""
    meta = getattr(user, "app_metadata", None) or {}
    return effective_tier(stored_tier(meta), meta, getattr(user, "created_at", None))


def trial_eligible(app_meta: dict | None) -> bool:
    """Can start the one free trial: never had one and isn't premium."""
    return stored_tier(app_meta) != "premium" and not trial_used(app_meta)


def athlete_has_premium(admin_db: Any, athlete_id: str) -> bool:
    """Premium access for an athlete, read fresh from GoTrue (for background jobs with no
    request). athletes.tier is only a mirror, written back once an expired trial makes a
    request, so it isn't trusted. Any failure counts as no access: background coach notes
    are skipped rather than sent to someone who may have lost premium."""
    try:
        res = admin_db.table("athletes").select("user_id").eq("id", athlete_id).limit(1).execute()
        rows = res.data or []
        user_id = rows[0].get("user_id") if rows else None
        if not user_id:
            return False
        got = admin_db.auth.admin.get_user_by_id(user_id)
        user = getattr(got, "user", None) or got
        return has_premium_access(user_effective_tier(user))
    except Exception as e:  # noqa: BLE001
        logger.warning("athlete_has_premium failed athlete_id=%s: %s", athlete_id, e, exc_info=True)
        return False
