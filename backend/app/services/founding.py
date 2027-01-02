"""The founding-member plan: an annual price (STRIPE_PRICE_FOUNDING / APPLE_IAP_PRODUCT_FOUNDING)
sold to the first FOUNDING_MEMBER_LIMIT subscribers, web and App Store together, and kept
for as long as that subscription stays active (docs/BILLING.md).

A spot is taken by every subscription ever paid on the founding plan (founding_paid_at,
set the first time it's active and never cleared), plus any founding
subscription that currently grants access but hasn't been charged yet (a card trial), so
a spot can't be sold twice meanwhile. A lapsed founding member doesn't free their spot,
and an account that ever had a founding subscription can't start another one.

The limit is checked when /upgrade loads and again when checkout starts. Two people
buying the last spot at the same moment can both get it (Stripe Checkout and the App
Store sheet aren't reservations); the count can end a few over, never lower.

App Store Sandbox purchases (App Review, TestFlight) and Stripe test-mode subscriptions
(both environment 'Sandbox') are never a sale: they don't take a spot, don't block a later real founding purchase, and never set
founding_paid_at.

Apple purchases can't be refused: the App Store charges before the server hears of it,
and iOS Settings lists every product in the group. A founding purchase past the limit or
by an account that already had one is still stored and honored, and logged as a warning.

Keep STRIPE_PRICE_FOUNDING / APPLE_IAP_PRODUCT_FOUNDING set while any founding subscriber
exists: they're how renewals and notifications are recognized. To stop selling early, set
FOUNDING_MEMBER_LIMIT=0."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from typing import Any, Optional

from app.config import settings
from app.services import entitlements

logger = logging.getLogger(__name__)

PLAN = "founding"
# Status that means a founding charge went through (past_due can follow a failed first
# charge after a trial, so it doesn't count on its own).
CHARGED_STATUSES = frozenset({"active"})
_COLS = "provider,provider_subscription_id,user_id,status,plan,founding_paid_at,environment"
_EPOCH = "1970-01-01T00:00:00+00:00"


def limit() -> int:
    return max(0, int(settings.FOUNDING_MEMBER_LIMIT or 0))


def _counts(row: dict) -> bool:
    if entitlements.is_sandbox(row):
        return False  # an App Store Sandbox purchase (App Review, TestFlight) isn't a sale
    return bool(row.get("founding_paid_at")) or (
        row.get("plan") == PLAN and entitlements.subscription_grants_premium(row)
    )


def _taken_sync(admin_db: Any) -> int:
    table = entitlements.TABLE
    on_plan = admin_db.table(table).select(_COLS).eq("plan", PLAN).execute().data or []
    paid = admin_db.table(table).select(_COLS).gte("founding_paid_at", _EPOCH).execute().data or []
    return len({(r.get("provider"), r.get("provider_subscription_id")) for r in [*on_plan, *paid] if _counts(r)})


def _user_founding_rows(admin_db: Any, user_id: str) -> list[dict]:
    rows = admin_db.table(entitlements.TABLE).select(_COLS).eq("user_id", user_id).execute().data or []
    return [r for r in rows if _counts(r)]


def _had_founding_sync(admin_db: Any, user_id: str) -> bool:
    """Paid a founding subscription before, or has one now (an unpaid checkout doesn't count)."""
    return bool(_user_founding_rows(admin_db, user_id))


def availability_sync(admin_db: Any, user_id: Optional[str]) -> dict:
    """{limit, spots_left, available, eligible}: available = spots remain at all; eligible =
    this account may buy one (never had a founding subscription)."""
    cap = limit()
    taken = _taken_sync(admin_db) if cap else 0
    left = max(0, cap - taken)
    eligible = bool(left) and not (user_id and _had_founding_sync(admin_db, user_id))
    return {"limit": cap, "spots_left": left, "available": left > 0, "eligible": eligible}


async def availability(admin_db: Any, user_id: Optional[str]) -> dict:
    return await asyncio.to_thread(availability_sync, admin_db, user_id)


def public(info: Optional[dict]) -> Optional[dict]:
    """What /upgrade shows: only while this account can buy it."""
    if not info or not info.get("eligible"):
        return None
    return {"limit": info["limit"], "spots_left": info["spots_left"]}


def mark_paid_sync(admin_db: Any, row: Optional[dict], already_paid: Any = None) -> None:
    """Record the first charge of a founding subscription (the spot is then used for good)."""
    if not row or row.get("plan") != PLAN or str(row.get("status") or "") not in CHARGED_STATUSES:
        return
    if entitlements.is_sandbox(row):
        return  # nobody was charged: a Sandbox purchase never takes a spot
    if already_paid or row.get("founding_paid_at"):
        return
    key = (row.get("provider"), row.get("provider_subscription_id"))
    user_id = row.get("user_id")
    if user_id:
        others = [r for r in _user_founding_rows(admin_db, user_id) if (r.get("provider"), r.get("provider_subscription_id")) != key]
        if others:
            logger.warning("founding: %s %s bought by an account that already had founding pricing", *key)
    if _taken_sync(admin_db) >= limit() + 1:
        logger.warning("founding: %s %s paid past the limit of %s", key[0], key[1], limit())
    now = datetime.now(timezone.utc).isoformat()
    admin_db.table(entitlements.TABLE).update({"founding_paid_at": now}).eq("provider", key[0]).eq(
        "provider_subscription_id", key[1]
    ).is_("founding_paid_at", "null").execute()
    logger.info("founding: %s %s paid", *key)


async def mark_paid(admin_db: Any, row: Optional[dict], already_paid: Any = None) -> None:
    await asyncio.to_thread(mark_paid_sync, admin_db, row, already_paid)
