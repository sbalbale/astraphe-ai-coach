"""One place that turns paid subscriptions into the account tier.

The tier lives in GoTrue app_metadata (athletes.tier is a mirror) and every premium gate
reads it through tiers.has_premium_access / user_effective_tier. Billing never gates
anything itself: it writes the tier here, so the existing trial and premium logic keeps
working unchanged:

- An active, trialing or past_due subscription (any provider: 'stripe' or 'apple') makes
  the account premium and records app_metadata.premium_source = provider. A sandbox
  subscription (environment 'Sandbox') counts only for allowlisted test accounts, because
  nobody paid for it: an App Store Sandbox purchase (App Review, TestFlight) for
  APPLE_IAP_SANDBOX_USER_IDS, a Stripe test-mode subscription for STRIPE_TEST_USER_IDS.
- When no subscription grants access any more, only premium that billing granted
  (premium_source set) is taken away. Premium an admin approved (no premium_source) is
  never touched, so existing premium users keep exactly the access they had.
- Taking billing premium away returns the account to its no-card trial if that trial
  (an explicit app_metadata.trial_ends_at) hasn't ended yet, otherwise to free.

With billing unconfigured nothing calls this module.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from typing import Any, Optional

from app.config import settings
from app.services.tiers import _parse_ts, stored_tier, user_effective_tier

logger = logging.getLogger(__name__)

TABLE = "subscriptions"
PROVIDERS = ("stripe", "apple")
# past_due keeps access while Stripe retries the card (Smart Retries); once it gives up
# the status becomes unpaid or canceled and access ends.
PAID_STATUSES = frozenset({"active", "trialing", "past_due"})
SOURCE_KEY = "premium_source"


SANDBOX = "Sandbox"
PRODUCTION = "Production"


def is_sandbox(row: Optional[dict]) -> bool:
    """Nobody paid: an App Store Sandbox purchase (App Review, TestFlight, sandbox testers)
    or a Stripe test-mode subscription. `environment` is 'Production' / 'Sandbox' for Apple
    rows; for Stripe rows 'Sandbox' (test mode), 'Production' (live) or null (a live row
    stored before test mode was recorded)."""
    return bool(row) and row.get("environment") == SANDBOX


def _ids(raw: Optional[str]) -> frozenset[str]:
    return frozenset(u.strip().lower() for u in (raw or "").split(",") if u.strip())


def sandbox_user_ids(provider: str = "apple") -> frozenset[str]:
    """Accounts whose sandbox subscriptions of `provider` grant Premium."""
    if provider == "stripe":
        return _ids(settings.STRIPE_TEST_USER_IDS)
    return _ids(settings.APPLE_IAP_SANDBOX_USER_IDS)


def is_sandbox_tester(user_id: Optional[str], provider: str) -> bool:
    return bool(user_id) and str(user_id).lower() in sandbox_user_ids(provider)


def has_paid_status(row: Optional[dict]) -> bool:
    """The row's status is a paying one, whatever environment it came from."""
    return bool(row) and str(row.get("status") or "") in PAID_STATUSES


def subscription_grants_premium(row: Optional[dict]) -> bool:
    """A paying status, and, for a sandbox row, an account on that provider's sandbox
    allowlist (APPLE_IAP_SANDBOX_USER_IDS or STRIPE_TEST_USER_IDS)."""
    if not has_paid_status(row):
        return False
    if is_sandbox(row):
        return is_sandbox_tester(row.get("user_id"), str(row.get("provider") or "apple"))
    return True


def decide_tier_update(app_meta: Optional[dict], subs: list[dict], now: Optional[datetime] = None) -> Optional[dict]:
    """The app_metadata patch that makes the tier match the subscriptions, or None when
    nothing changes. Pure."""
    meta = app_meta or {}
    now = now or datetime.now(timezone.utc)
    stored = stored_tier(meta)
    source = meta.get(SOURCE_KEY)
    paying = [s for s in subs if subscription_grants_premium(s)]
    if paying:
        if stored == "premium":
            return None  # already premium (billing or admin); leave the source as it is
        return {"tier": "premium", SOURCE_KEY: str(paying[0].get("provider") or "stripe")}
    if stored == "premium" and source in PROVIDERS:
        trial_end = _parse_ts(meta.get("trial_ends_at"))
        new_tier = "trial" if trial_end is not None and trial_end > now else "free"
        return {"tier": new_tier, SOURCE_KEY: None}
    return None


def list_subscriptions(admin_db: Any, user_id: str) -> list[dict]:
    res = admin_db.table(TABLE).select("*").eq("user_id", user_id).execute()
    return list(res.data or [])


def _user_of(res: Any) -> Any:
    return getattr(res, "user", None) or res


def _apply(admin_db: Any, user_id: str) -> tuple[str, bool]:
    """Blocking: read the user and their subscriptions, write the tier if it changed.
    Returns (effective tier, changed)."""
    user = _user_of(admin_db.auth.admin.get_user_by_id(user_id))
    meta = dict(getattr(user, "app_metadata", None) or {})
    subs = list_subscriptions(admin_db, user_id)
    patch = decide_tier_update(meta, subs)
    if patch is None:
        return user_effective_tier(user), False
    admin_db.auth.admin.update_user_by_id(user_id, {"app_metadata": patch})
    try:
        admin_db.table("athletes").update({"tier": patch["tier"]}).eq("user_id", user_id).execute()
    except Exception as e:  # noqa: BLE001 - only a mirror; app_metadata is the source of truth
        logger.warning("entitlements: athletes.tier sync failed user_id=%s: %s", user_id, e, exc_info=True)
    logger.info("entitlements: user_id=%s tier %s -> %s", user_id, meta.get("tier"), patch["tier"])
    return patch["tier"], True


async def sync_user_entitlement(admin_db: Any, user_id: str) -> str:
    """Recompute and store the tier for one user from their subscriptions. Returns the
    effective tier. Raises on a GoTrue/DB failure (a webhook should then be retried)."""
    tier, changed = await asyncio.to_thread(_apply, admin_db, user_id)
    if changed:
        from app.dependencies import _trial_expiry_written, invalidate_user_config

        _trial_expiry_written.discard(user_id)  # a stale expiry write-back must not undo this
        await invalidate_user_config(user_id)
    return tier
