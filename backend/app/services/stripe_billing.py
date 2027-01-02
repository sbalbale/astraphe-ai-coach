"""Web subscriptions through Stripe: Checkout, the Customer Portal, webhook events, and the
auto-renewal reminders.

- Checkout is Stripe-hosted (card data never touches Astraphe AI: PCI DSS SAQ-A) with Stripe
  Tax (automatic_tax), or with Managed Payments (STRIPE_MANAGED_PAYMENTS) Stripe as merchant
  of record, and a required billing address. Astraphe AI is US-only: a completed
  checkout with a non-US billing address is cancelled and refunded at once.
- Cancellation is one click in the Stripe Customer Portal.
- A chargeback (charge.dispute.created) or a full refund (charge.refunded, including
  Link's refunds under Managed Payments) cancels the subscription at once.
- Webhook events are deduplicated by event id (billing_events), and each subscription is
  re-read from Stripe before it is stored, so out-of-order events can't leave a stale
  status. The tier itself is written by services/entitlements.py.
- Every email (acknowledgment, reminders, receipts, notices) is claimed once in
  billing_events before it is sent, so webhook retries, several API replicas and the
  reminder sweep never send it twice.

Test mode (docs/PAYMENTS_TESTING.md): the key prefix (sk_test_ / rk_test_) makes this API
a test-mode one. Every subscription it stores gets environment 'Sandbox' (a live one
'Production'), and each API only reads, reminds, bills and cancels rows of its own mode, so
a staging API on Stripe test mode and the production API can share one database. A
test-mode row grants Premium only to STRIPE_TEST_USER_IDS, never counts toward founding
spots, and a test-mode API refuses Checkout and the Portal to everyone else.

Nothing here runs unless stripe_client.billing_enabled().
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from app.config import settings
from app.services import billing_notices as notices
from app.models.consent import age_band, parse_dob
from app.services import entitlements, founding
from app.services import stripe_client as sc
from app.services.resend_service import email_delivery, send_email
from app.services.tiers import stored_tier, trial_used

logger = logging.getLogger(__name__)

EVENTS_TABLE = "billing_events"
SUBS_TABLE = entitlements.TABLE
PLANS = ("monthly", "annual", "founding")
PLAN_INTERVAL = {"monthly": "month", "annual": "year", "founding": "year"}
INTERVAL_PLAN = {"month": "monthly", "year": "annual"}
# The payer acknowledgment next to the renewal consent box (docs/BILLING.md, "Who pays").
# A minor account holder (13-17, from the date of birth) gets the parent / guardian wording.
PAYER_ACK_TEXT = {
    "adult_or_guardian": (
        "I'm 18 or older, or I'm the parent or guardian of this account holder and I agree to "
        "the Subscription Terms on their behalf."
    ),
    "guardian": (
        "I'm the parent or guardian of this account holder and I agree to the Subscription "
        "Terms on their behalf."
    ),
}
# Above the trial reminder window's upper bound, so the reminder never goes out on day 0.
MIN_TRIAL_DAYS = 8
# Reminder windows, in days before the event (Subscription Terms Sections 3 and 4).
TRIAL_REMINDER_DAYS = (5, 7)
RENEWAL_REMINDER_DAYS = (15, 30)
HANDLED_EVENTS = frozenset(
    {
        "checkout.session.completed",
        "customer.subscription.created",
        "customer.subscription.updated",
        "customer.subscription.deleted",
        "customer.subscription.trial_will_end",
        "invoice.paid",
        "invoice.payment_failed",
        # A chargeback, or a full refund (ours, or Link's under Managed Payments), ends
        # Premium at once.
        "charge.dispute.created",
        "charge.refunded",
    }
)
# Statuses of a subscription that is already over (nothing left to cancel).
ENDED_STATUSES = frozenset({"canceled", "incomplete_expired"})
_PRICE_TTL = 600.0
_price_cache: dict[str, tuple[float, dict]] = {}


class BillingError(Exception):
    def __init__(self, status_code: int, detail: str):
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


# --- small helpers -----------------------------------------------------------------------------

def _ts(value: Any) -> Optional[str]:
    if value in (None, "", 0):
        return None
    try:
        return datetime.fromtimestamp(int(value), tz=timezone.utc).isoformat()
    except (TypeError, ValueError, OverflowError):
        return None


def _dt(value: Any) -> Optional[datetime]:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(int(value), tz=timezone.utc)
    if isinstance(value, str) and value:
        try:
            d = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    return None


def _id(value: Any) -> Optional[str]:
    """A Stripe reference that may be an id string or an expanded object."""
    if isinstance(value, dict):
        return value.get("id")
    return value or None


def configured_prices() -> dict[str, str]:
    out = {}
    if settings.STRIPE_PRICE_MONTHLY:
        out["monthly"] = settings.STRIPE_PRICE_MONTHLY
    if settings.STRIPE_PRICE_ANNUAL:
        out["annual"] = settings.STRIPE_PRICE_ANNUAL
    if settings.STRIPE_PRICE_FOUNDING:
        out["founding"] = settings.STRIPE_PRICE_FOUNDING
    return out


def plan_for_price(price_id: Optional[str], interval: Optional[str]) -> Optional[str]:
    if price_id and settings.STRIPE_PRICE_FOUNDING and price_id == settings.STRIPE_PRICE_FOUNDING:
        return founding.PLAN
    return INTERVAL_PLAN.get(interval or "")


def _payer_role_sync(admin_db: Any, user_id: str) -> str:
    """'guardian' when the account holder is a minor (13-17), else 'adult_or_guardian'."""
    res = admin_db.table("athletes").select("date_of_birth").eq("user_id", user_id).limit(1).execute()
    rows = res.data or []
    dob = parse_dob(rows[0].get("date_of_birth")) if rows else None
    return "guardian" if age_band(dob) == "minor" else "adult_or_guardian"


async def payer_role(admin_db: Any, user_id: str) -> str:
    return await asyncio.to_thread(_payer_role_sync, admin_db, user_id)


def configured_trial_days() -> int:
    days = int(settings.STRIPE_TRIAL_DAYS or 0)
    if days <= 0:
        return 0
    if days < MIN_TRIAL_DAYS:
        logger.warning("billing: STRIPE_TRIAL_DAYS=%s is under %s; no Stripe trial is offered", days, MIN_TRIAL_DAYS)
        return 0
    return days


def trial_days_for(app_meta: Optional[dict]) -> int:
    """A card trial only for an account that never had the app's no-card trial."""
    if trial_used(app_meta) or stored_tier(app_meta) == "premium":
        return 0
    return configured_trial_days()


async def get_price(price_id: str) -> dict:
    """{id, amount_cents, currency, interval} of a recurring Price, cached for 10 minutes so
    the amount shown next to the button is the one Checkout charges."""
    hit = _price_cache.get(price_id)
    if hit and time.monotonic() - hit[0] < _PRICE_TTL:
        return hit[1]
    p = await sc.request("GET", f"/prices/{price_id}")
    recurring = p.get("recurring") or {}
    if (recurring.get("interval_count") or 1) != 1 or recurring.get("interval") not in ("month", "year"):
        raise BillingError(500, "Billing is misconfigured.")
    out = {
        "id": p.get("id") or price_id,
        "amount_cents": p.get("unit_amount"),
        "currency": p.get("currency") or "usd",
        "interval": recurring.get("interval"),
    }
    _price_cache[price_id] = (time.monotonic(), out)
    return out


def clear_price_cache() -> None:
    _price_cache.clear()


# --- event / email claims ----------------------------------------------------------------------

def _claim_sync(admin_db: Any, key: str, kind: str) -> bool:
    try:
        admin_db.table(EVENTS_TABLE).insert({"event_id": key, "type": kind}).execute()
        return True
    except Exception as e:  # noqa: BLE001
        # A duplicate key means another delivery/replica already has it.
        existing = admin_db.table(EVENTS_TABLE).select("event_id").eq("event_id", key).limit(1).execute()
        if existing.data:
            return False
        raise e


async def claim(admin_db: Any, key: str, kind: str) -> bool:
    """True the first time a key is claimed, False ever after."""
    return await asyncio.to_thread(_claim_sync, admin_db, key, kind)


async def release(admin_db: Any, key: str) -> None:
    try:
        await asyncio.to_thread(admin_db.table(EVENTS_TABLE).delete().eq("event_id", key).execute)
    except Exception as e:  # noqa: BLE001 - the event then counts as done; logged for replay
        logger.error("billing: couldn't release claim %s: %s", key, e, exc_info=True)


class EmailNotSent(Exception):
    """A required billing email couldn't be sent; the webhook fails so Stripe retries it."""


async def _email_user(
    admin_db: Any, user_id: str, key: str, message: tuple[str, str, str], *, required: bool = False
) -> bool:
    """Send one billing email to the account's address, at most once per key.

    A failed send releases the claim. The sweep's own emails are retried by the next
    sweep; webhook emails pass required=True and raise instead, so the event's claim is
    released too and Stripe redelivers it. Nothing is raised when email is switched off
    (EMAIL_DELIVERY) or the account has no address: a retry couldn't change that."""
    if not await claim(admin_db, key, "email"):
        return False
    lookup_failed = False
    try:
        got = await asyncio.to_thread(admin_db.auth.admin.get_user_by_id, user_id)
        user = getattr(got, "user", None) or got
        to = getattr(user, "email", None)
    except Exception as e:  # noqa: BLE001
        logger.warning("billing: email lookup failed user_id=%s: %s", user_id, e, exc_info=True)
        to, lookup_failed = None, True
    ok = False
    if to:
        subject, text, html = message
        ok = await send_email(to, subject, text, html)
    if ok:
        return True
    await release(admin_db, key)
    if required and email_delivery() != "off" and (to or lookup_failed):
        raise EmailNotSent(f"billing email {key.split(':')[1]} not sent")
    return False


# --- subscriptions table -------------------------------------------------------------------------

def in_mode(row: Optional[dict]) -> bool:
    """The row belongs to this API's Stripe mode: a test-mode row ('Sandbox') to a test
    API, a live one ('Production', or null from before the mode was recorded) to a live
    API. The other mode's ids don't exist for this key, so they're never sent to Stripe."""
    return bool(row) and entitlements.is_sandbox(row) == sc.test_mode()


def require_tester(user_id: Optional[str]) -> None:
    """A test-mode API serves Checkout and the Portal only to STRIPE_TEST_USER_IDS."""
    if sc.test_mode() and not entitlements.is_sandbox_tester(user_id, "stripe"):
        raise BillingError(403, "This is a test server. Subscribe in the Astraphe AI app.")


def _all_rows_sync(admin_db: Any, user_id: str) -> list[dict]:
    """Every Stripe row of the user, test and live."""
    res = admin_db.table(SUBS_TABLE).select("*").eq("user_id", user_id).eq("provider", "stripe").execute()
    return list(res.data or [])


def _rows_sync(admin_db: Any, user_id: str) -> list[dict]:
    """The user's Stripe rows in this API's mode (in_mode)."""
    return [r for r in _all_rows_sync(admin_db, user_id) if in_mode(r)]


async def stripe_rows(admin_db: Any, user_id: str) -> list[dict]:
    return await asyncio.to_thread(_rows_sync, admin_db, user_id)


def current_row(rows: list[dict]) -> Optional[dict]:
    """The subscription to show: one that grants access, else the most recently updated."""
    if not rows:
        return None
    paying = [r for r in rows if entitlements.subscription_grants_premium(r)]
    pool = paying or rows
    return sorted(pool, key=lambda r: str(r.get("updated_at") or r.get("created_at") or ""), reverse=True)[0]


def public_subscription(row: Optional[dict]) -> Optional[dict]:
    if not row:
        return None
    out = {
        k: row.get(k)
        for k in (
            "provider",
            "status",
            "plan",
            "amount_cents",
            "currency",
            "cancel_at_period_end",
            "current_period_end",
            "trial_end",
        )
    }
    out["interval"] = row.get("billing_interval")
    return out


def row_from_subscription(sub: dict, user_id: str, athlete_id: Optional[str]) -> dict:
    items = ((sub.get("items") or {}).get("data") or [])
    item = items[0] if items else {}
    price = item.get("price") or {}
    interval = (price.get("recurring") or {}).get("interval")
    meta = sub.get("metadata") or {}
    # Sandbox unless both the key and the object say live: a test-mode subscription must
    # never be stored as paid.
    live = not sc.test_mode() and sub.get("livemode") is not False
    row = {
        "user_id": user_id,
        "athlete_id": athlete_id,
        "provider": "stripe",
        "environment": entitlements.PRODUCTION if live else entitlements.SANDBOX,
        "provider_subscription_id": sub["id"],
        "provider_customer_id": _id(sub.get("customer")),
        "status": sub.get("status") or "incomplete",
        "price_id": price.get("id"),
        "plan": plan_for_price(price.get("id"), interval),
        "billing_interval": interval,
        "amount_cents": price.get("unit_amount"),
        "currency": price.get("currency"),
        "cancel_at_period_end": bool(sub.get("cancel_at_period_end")),
        "current_period_end": _ts(sub.get("current_period_end") or item.get("current_period_end")),
        "trial_end": _ts(sub.get("trial_end")),
        "started_at": _ts(sub.get("start_date")),
        "canceled_at": _ts(sub.get("canceled_at")),
        "ended_at": _ts(sub.get("ended_at")),
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    if meta.get("consent_at"):
        row["consent_at"] = meta.get("consent_at")
        row["consent_terms_version"] = meta.get("terms_version")
    if meta.get("payer_ack_at") and meta.get("payer_ack_role") in PAYER_ACK_TEXT:
        row["payer_ack_at"] = meta.get("payer_ack_at")
        row["payer_ack_role"] = meta.get("payer_ack_role")
    return row


def _find_user_sync(admin_db: Any, sub: dict, fallback_user_id: Optional[str]) -> Optional[str]:
    user_id = (sub.get("metadata") or {}).get("user_id") or fallback_user_id
    if user_id:
        return user_id
    res = (
        admin_db.table(SUBS_TABLE)
        .select("user_id")
        .eq("provider", "stripe")
        .eq("provider_subscription_id", sub["id"])
        .limit(1)
        .execute()
    )
    if res.data:
        return res.data[0].get("user_id")
    cust = _id(sub.get("customer"))
    if cust:
        res = (
            admin_db.table(SUBS_TABLE).select("user_id").eq("provider_customer_id", cust).limit(1).execute()
        )
        if res.data:
            return res.data[0].get("user_id")
    return None


def _is_fk_violation(e: Exception) -> bool:
    msg = str(e)
    return "23503" in msg or "foreign key" in msg.lower()


def _is_unique_violation(e: Exception) -> bool:
    msg = str(e)
    return "23505" in msg or "duplicate key" in msg.lower()


def _sub_query(admin_db: Any, sub_id: str):
    return admin_db.table(SUBS_TABLE).select("*").eq("provider", "stripe").eq("provider_subscription_id", sub_id)


def _store_sync(
    admin_db: Any, sub: dict, fallback_user_id: Optional[str], fetched_at: str
) -> tuple[Optional[dict], Optional[dict]]:
    """Store a subscription read from Stripe at `fetched_at`. A row already written from a
    later read (synced_at newer) wins, so two events handled at once can't leave the older
    status behind. Returns (row as stored now, previous row)."""
    user_id = _find_user_sync(admin_db, sub, fallback_user_id)
    if not user_id:
        logger.warning("billing: subscription %s has no Astraphe AI user; not stored", sub.get("id"))
        return None, None
    prev_res = _sub_query(admin_db, sub["id"]).limit(1).execute()
    prev = prev_res.data[0] if prev_res.data else None
    ath = admin_db.table("athletes").select("id").eq("user_id", user_id).limit(1).execute()
    athlete_id = ath.data[0].get("id") if ath.data else None
    row = {**row_from_subscription(sub, user_id, athlete_id), "synced_at": fetched_at}
    try:
        if prev is None:
            try:
                admin_db.table(SUBS_TABLE).insert(row).execute()
                return row, None
            except Exception as e:  # noqa: BLE001
                if not _is_unique_violation(e):
                    raise
                # Another delivery inserted it first: fall through to the guarded update.
        res = (
            admin_db.table(SUBS_TABLE)
            .update(row)
            .eq("provider", "stripe")
            .eq("provider_subscription_id", sub["id"])
            .lt("synced_at", fetched_at)
            .execute()
        )
    except Exception as e:  # noqa: BLE001
        if _is_fk_violation(e):
            # The account was deleted (its rows cascade away); nothing to store.
            logger.info("billing: user %s is gone; subscription %s not stored", user_id, sub.get("id"))
            return None, prev
        raise
    if res.data:
        return row, prev
    logger.info("billing: newer data already stored for %s; keeping it", sub.get("id"))
    cur = _sub_query(admin_db, sub["id"]).limit(1).execute()
    return (cur.data[0] if cur.data else None), prev


async def sync_subscription(
    admin_db: Any, subscription_id: str, fallback_user_id: Optional[str] = None
) -> tuple[Optional[dict], Optional[dict]]:
    """Re-read a subscription from Stripe, store it, and update the tier.
    Returns (stored row, previous row)."""
    fetched_at = datetime.now(timezone.utc).isoformat()
    sub = await sc.request("GET", f"/subscriptions/{subscription_id}")
    row, prev = await asyncio.to_thread(_store_sync, admin_db, sub, fallback_user_id, fetched_at)
    if row:
        await founding.mark_paid(admin_db, row, (prev or {}).get("founding_paid_at"))
        await entitlements.sync_user_entitlement(admin_db, row["user_id"])
    return row, prev


# --- checkout and portal ---------------------------------------------------------------------------

def renewal_terms_text(price: dict, trial_days: int) -> str:
    """The short renewal disclosure also shown on Stripe's page above the Pay button."""
    per = notices.PERIOD_WORDS.get(price.get("interval") or "", "period")
    amount = notices.money(price.get("amount_cents"), price.get("currency"))
    trial = (
        f"Free for {trial_days} days, then {amount} per {per} plus tax, charged when the trial ends. "
        if trial_days
        else ""
    )
    return (
        f"{trial}Renews automatically every {per} at {amount} plus tax until you cancel. "
        "Cancel anytime online in Profile → Subscription → Manage subscription."
    )


async def create_checkout(
    admin_db: Any, user: Any, plan: str, consent: bool, terms_version: str, payer_ack: bool = False
) -> str:
    require_tester(user.id)
    if plan not in PLANS:
        raise BillingError(400, "Choose a plan.")
    price_id = configured_prices().get(plan)
    if not price_id:
        raise BillingError(400, "That plan isn't available.")
    if consent is not True:
        raise BillingError(400, "Please confirm you agree to the automatic renewal terms.")
    if payer_ack is not True:
        raise BillingError(400, "Please confirm who is paying for this subscription.")
    if terms_version != settings.BILLING_TERMS_VERSION:
        raise BillingError(409, "The subscription terms have changed. Reload the page and review them.")
    meta = getattr(user, "app_metadata", None) or {}
    rows = await stripe_rows(admin_db, user.id)
    if any(entitlements.subscription_grants_premium(r) for r in rows):
        raise BillingError(409, "You already have a subscription. Use Manage subscription to change it.")
    if stored_tier(meta) == "premium":
        raise BillingError(409, "You already have Premium.")
    if plan == founding.PLAN:
        spots = await founding.availability(admin_db, user.id)
        if not spots["available"]:
            raise BillingError(409, "Founding memberships are sold out. Choose another plan.")
        if not spots["eligible"]:
            raise BillingError(409, "Founding pricing is only for a first founding membership. Choose another plan.")
    price = await get_price(price_id)
    trial_days = trial_days_for(meta)
    role = await payer_role(admin_db, user.id)
    consent_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    sub_meta = {
        "user_id": user.id,
        "plan": plan,
        "consent_at": consent_at,
        "terms_version": terms_version,
        "payer_ack_at": consent_at,
        "payer_ack_role": role,
    }
    customer = next((r.get("provider_customer_id") for r in rows if r.get("provider_customer_id")), None)
    base = settings.BILLING_RETURN_URL
    sep = "&" if "?" in base else "?"
    params: dict[str, Any] = {
        "mode": "subscription",
        "line_items": [{"price": price_id, "quantity": 1}],
        "client_reference_id": user.id,
        "metadata": sub_meta,
        "subscription_data": {
            "metadata": sub_meta,
            "trial_period_days": trial_days or None,
        },
        "billing_address_collection": "required",
        "success_url": f"{base}{sep}checkout=success",
        "cancel_url": f"{base}{sep}checkout=cancelled",
    }
    if settings.STRIPE_MANAGED_PAYMENTS:
        # Stripe is the merchant of record: it calculates tax, owns the customer's name and
        # address, and shows its own standard payment terms. It refuses custom_text, so the
        # renewal terms appear only on /upgrade, next to the consent checkbox.
        params["managed_payments"] = {"enabled": True}
    else:
        params["automatic_tax"] = {"enabled": True}
        params["custom_text"] = {"submit": {"message": renewal_terms_text(price, trial_days)}}
    if customer:
        params["customer"] = customer
        if not settings.STRIPE_MANAGED_PAYMENTS:
            # Stripe Tax needs the address Checkout collects saved on the existing customer.
            params["customer_update"] = {"address": "auto", "name": "auto"}
    elif getattr(user, "email", None):
        params["customer_email"] = user.email
    session = await sc.request("POST", "/checkout/sessions", params)
    url = session.get("url")
    if not url:
        raise BillingError(502, "Couldn't start checkout. Try again.")
    return url


async def create_portal(admin_db: Any, user: Any) -> str:
    require_tester(user.id)
    rows = await stripe_rows(admin_db, user.id)
    row = current_row(rows)
    customer = row.get("provider_customer_id") if row else None
    if not customer:
        raise BillingError(404, "No web subscription to manage.")
    session = await sc.request(
        "POST", "/billing_portal/sessions", {"customer": customer, "return_url": settings.BILLING_RETURN_URL}
    )
    url = session.get("url")
    if not url:
        raise BillingError(502, "Couldn't open subscription management. Try again.")
    return url


# --- webhook events --------------------------------------------------------------------------------

def invoice_subscription_id(inv: dict) -> Optional[str]:
    """The invoice's subscription: parent.subscription_details.subscription since API
    version basil, top-level subscription before it."""
    details = ((inv.get("parent") or {}).get("subscription_details") or {})
    return _id(details.get("subscription")) or _id(inv.get("subscription"))


def invoice_payment_intent(inv: dict) -> Optional[str]:
    """The paid payment intent of an invoice fetched with expand[]=payments (basil), or
    the top-level payment_intent of older API versions."""
    for p in ((inv.get("payments") or {}).get("data") or []):
        pay = p.get("payment") or {}
        if pay.get("type", "payment_intent") == "payment_intent" and p.get("status") in (None, "paid"):
            pi = _id(pay.get("payment_intent"))
            if pi:
                return pi
    return _id(inv.get("payment_intent"))


async def _cancel_and_refund(sub_id: str) -> bool:
    """Cancel a subscription at once and refund its first payment. Returns refunded."""
    sub = await sc.request("DELETE", f"/subscriptions/{sub_id}", idempotency_key=f"reject-cancel-{sub_id}")
    inv_id = _id(sub.get("latest_invoice"))
    if not inv_id:
        return False
    inv = await sc.request("GET", f"/invoices/{inv_id}", {"expand": ["payments"]})
    pi = invoice_payment_intent(inv)
    if pi and (inv.get("amount_paid") or 0) > 0:
        await sc.request("POST", "/refunds", {"payment_intent": pi}, idempotency_key=f"reject-refund-{pi}")
        return True
    return False


async def _charge_payment_intent(obj: dict) -> Optional[str]:
    """The payment intent behind a Charge or a Dispute (both carry `payment_intent`; a
    dispute without one is looked up through its charge)."""
    pi = _id(obj.get("payment_intent"))
    if pi:
        return pi
    charge_id = _id(obj.get("charge")) if obj.get("object") == "dispute" else None
    if not charge_id:
        return None
    charge = await sc.request("GET", f"/charges/{charge_id}")
    return _id(charge.get("payment_intent"))


async def subscription_for_payment_intent(pi: str) -> Optional[str]:
    """The subscription a payment intent paid for, or None for a payment that isn't an
    invoice's.

    Since API version basil, Charge and PaymentIntent no longer have an `invoice` field
    (and Invoice no longer has `payment_intent`); the link is the InvoicePayment object.
    List invoice payments by payment intent, then read the invoice's
    parent.subscription_details.subscription (invoice_subscription_id)."""
    res = await sc.request(
        "GET",
        "/invoice_payments",
        {"payment": {"type": "payment_intent", "payment_intent": pi}, "limit": 10},
    )
    for ip in res.get("data") or []:
        inv_id = _id(ip.get("invoice"))
        if not inv_id:
            continue
        inv = await sc.request("GET", f"/invoices/{inv_id}")
        sub_id = invoice_subscription_id(inv)
        if sub_id:
            return sub_id
    return None


async def _end_now_for_payment(admin_db: Any, obj: dict, why: str) -> Optional[str]:
    """Cancel the subscription a disputed or fully refunded payment was for, at once and
    without a refund (a dispute already moves the money; a refund already returned it),
    then re-sync it so the tier drops. Returns the subscription id, or None when the
    payment wasn't a subscription's. Safe to repeat: an ended subscription is only
    re-synced, and the cancel has an idempotency key."""
    pi = await _charge_payment_intent(obj)
    if not pi:
        logger.info("billing: %s %s has no payment intent; nothing to end", why, obj.get("id"))
        return None
    sub_id = await subscription_for_payment_intent(pi)
    if not sub_id:
        logger.info("billing: %s %s (%s) isn't a subscription payment", why, obj.get("id"), pi)
        return None
    sub = await sc.request("GET", f"/subscriptions/{sub_id}")
    if sub.get("status") not in ENDED_STATUSES:
        try:
            await sc.request("DELETE", f"/subscriptions/{sub_id}", idempotency_key=f"{why}-cancel-{sub_id}")
        except sc.StripeError as e:
            if e.status != 404:
                raise
    await sync_subscription(admin_db, sub_id)
    logger.warning("billing: subscription %s ended at once after %s %s", sub_id, why, obj.get("id"))
    return sub_id


def _fully_refunded(charge: dict) -> bool:
    amount = charge.get("amount") or 0
    return bool(charge.get("refunded")) or (amount > 0 and (charge.get("amount_refunded") or 0) >= amount)


async def _reject_non_us(admin_db: Any, session: dict, user_id: Optional[str]) -> None:
    """Cancel and refund a subscription bought with a non-US billing address."""
    sub_id = _id(session.get("subscription"))
    refunded = False
    if sub_id:
        refunded = await _cancel_and_refund(sub_id)
        await sync_subscription(admin_db, sub_id, user_id)
    logger.warning("billing: non-US checkout %s cancelled (refunded=%s)", session.get("id"), refunded)
    if user_id:
        await _email_user(
            admin_db, user_id, f"mail:non-us:{session.get('id')}", notices.not_available(refunded=refunded), required=True
        )


async def _on_checkout_completed(admin_db: Any, session: dict) -> None:
    if session.get("mode") != "subscription":
        return
    user_id = session.get("client_reference_id") or (session.get("metadata") or {}).get("user_id")
    country = (((session.get("customer_details") or {}).get("address") or {}).get("country") or "").upper()
    if country != "US":
        await _reject_non_us(admin_db, session, user_id)
        return
    sub_id = _id(session.get("subscription"))
    if not sub_id:
        return
    if user_id:
        # Two checkouts finished (two tabs or devices): keep the first, undo this one.
        others = [
            r
            for r in await stripe_rows(admin_db, user_id)
            if r.get("provider_subscription_id") != sub_id and entitlements.subscription_grants_premium(r)
        ]
        if others:
            refunded = await _cancel_and_refund(sub_id)
            await sync_subscription(admin_db, sub_id, user_id)
            logger.warning("billing: duplicate subscription %s for user_id=%s cancelled", sub_id, user_id)
            await _email_user(
                admin_db, user_id, f"mail:duplicate:{sub_id}", notices.duplicate(refunded=refunded), required=True
            )
            return
    row, _prev = await sync_subscription(admin_db, sub_id, user_id)
    if not row:
        return
    msg = notices.acknowledgment(
        amount_cents=row.get("amount_cents"),
        currency=row.get("currency"),
        interval=row.get("billing_interval"),
        trial_end=_dt(row.get("trial_end")) if row.get("status") == "trialing" else None,
        next_charge=_dt(row.get("current_period_end")),
        plan=row.get("plan"),
    )
    await _email_user(admin_db, row["user_id"], f"mail:ack:{sub_id}", msg, required=True)


async def _send_trial_reminder(admin_db: Any, row: dict, required: bool = False) -> bool:
    msg = notices.trial_ending(
        amount_cents=row.get("amount_cents"),
        currency=row.get("currency"),
        interval=row.get("billing_interval"),
        trial_end=_dt(row.get("trial_end")),
        plan=row.get("plan"),
    )
    key = f"mail:trial:{row['provider_subscription_id']}:{row.get('trial_end')}"
    return await _email_user(admin_db, row["user_id"], key, msg, required=required)


async def handle_event(admin_db: Any, event: dict) -> None:
    """Apply one verified event. Raises to have Stripe retry it."""
    etype = event.get("type")
    obj = ((event.get("data") or {}).get("object")) or {}
    if etype == "checkout.session.completed":
        await _on_checkout_completed(admin_db, obj)
    elif etype in ("customer.subscription.created", "customer.subscription.updated", "customer.subscription.deleted"):
        row, prev = await sync_subscription(admin_db, obj["id"])
        if (
            row
            and row.get("cancel_at_period_end")
            and row.get("status") in entitlements.PAID_STATUSES
            and not (prev or {}).get("cancel_at_period_end")
        ):
            msg = notices.cancellation(access_until=_dt(row.get("current_period_end")))
            await _email_user(admin_db, row["user_id"], f"mail:cancel:{obj['id']}:{row.get('current_period_end')}", msg, required=True)
    elif etype == "customer.subscription.trial_will_end":
        # Stripe sends this 3 days before the trial ends. The sweep normally sent the
        # reminder 5-7 days out already (same claim key); this is the fallback.
        row, _prev = await sync_subscription(admin_db, obj["id"])
        if row and row.get("status") == "trialing":
            await _send_trial_reminder(admin_db, row, required=True)
    elif etype == "charge.dispute.created":
        # A chargeback: the money is already on its way back, so access ends now.
        await _end_now_for_payment(admin_db, obj, "dispute")
    elif etype == "charge.refunded":
        # Only a full refund ends access (a partial refund is a goodwill credit). Covers
        # refunds from the Dashboard, our own non-US / duplicate refunds (already
        # cancelled: only re-synced) and, with Managed Payments, Link's refunds.
        if _fully_refunded(obj):
            await _end_now_for_payment(admin_db, obj, "refund")
        else:
            logger.info("billing: partial refund on %s; subscription kept", obj.get("id"))
    elif etype in ("invoice.paid", "invoice.payment_failed"):
        sub_id = invoice_subscription_id(obj)
        if not sub_id:
            return
        row, _prev = await sync_subscription(admin_db, sub_id)
        if not row:
            return
        if etype == "invoice.paid":
            # With Managed Payments, Stripe (Link) always emails the receipt itself.
            if (
                not settings.STRIPE_MANAGED_PAYMENTS
                and obj.get("billing_reason") != "subscription_create"
                and (obj.get("amount_paid") or 0) > 0
            ):
                lines = ((obj.get("lines") or {}).get("data") or [])
                period_end = ((lines[0].get("period") or {}).get("end")) if lines else None
                msg = notices.receipt(
                    amount_cents=obj.get("amount_paid"),
                    currency=obj.get("currency"),
                    interval=row.get("billing_interval"),
                    period_end=_dt(period_end) or _dt(row.get("current_period_end")),
                )
                await _email_user(admin_db, row["user_id"], f"mail:receipt:{obj.get('id')}", msg, required=True)
        else:
            msg = notices.payment_failed(amount_cents=obj.get("amount_due"), currency=obj.get("currency"))
            await _email_user(admin_db, row["user_id"], f"mail:payfail:{obj.get('id')}", msg, required=True)


async def process_webhook(admin_db: Any, event: dict) -> bool:
    """Deduplicate by event id and apply. Returns False for a repeat delivery."""
    etype = event.get("type")
    if etype not in HANDLED_EVENTS:
        return True
    key = f"evt:{event['id']}"
    if not await claim(admin_db, key, str(etype)):
        return False
    try:
        await handle_event(admin_db, event)
    except Exception:
        await release(admin_db, key)  # let Stripe's retry run it again
        raise
    return True


# --- reminders (sweep) -----------------------------------------------------------------------------

def _between_sync(admin_db: Any, column: str, lo: datetime, hi: datetime, **eq: Any) -> list[dict]:
    q = admin_db.table(SUBS_TABLE).select("*").eq("provider", "stripe")
    for k, v in eq.items():
        q = q.eq(k, v)
    q = q.gte(column, lo.isoformat()).lte(column, hi.isoformat())
    return [r for r in (q.execute().data or []) if in_mode(r)]


def _monthly_active_sync(admin_db: Any) -> list[dict]:
    out: list[dict] = []
    start = 0
    while True:
        res = (
            admin_db.table(SUBS_TABLE)
            .select("*")
            .eq("provider", "stripe")
            .eq("billing_interval", "month")
            .eq("cancel_at_period_end", False)
            .in_("status", ["active", "past_due"])
            .range(start, start + 999)
            .execute()
        )
        rows = list(res.data or [])
        out.extend(r for r in rows if in_mode(r))
        if len(rows) < 1000:
            return out
        start += 1000


async def run_reminders(admin_db: Any, now: Optional[datetime] = None) -> dict[str, int]:
    """Send the trial-ending, annual-renewal and yearly reminders that are due."""
    now = now or datetime.now(timezone.utc)
    sent = {"trial": 0, "renewal": 0, "yearly": 0}
    lo, hi = TRIAL_REMINDER_DAYS
    for row in await asyncio.to_thread(
        _between_sync, admin_db, "trial_end", now + timedelta(days=lo), now + timedelta(days=hi), status="trialing"
    ):
        if not row.get("cancel_at_period_end") and await _send_trial_reminder(admin_db, row):
            sent["trial"] += 1
    lo, hi = RENEWAL_REMINDER_DAYS
    for row in await asyncio.to_thread(
        _between_sync,
        admin_db,
        "current_period_end",
        now + timedelta(days=lo),
        now + timedelta(days=hi),
        billing_interval="year",
        cancel_at_period_end=False,
    ):
        if row.get("status") not in entitlements.PAID_STATUSES:
            continue
        msg = notices.annual_renewal(
            amount_cents=row.get("amount_cents"),
            currency=row.get("currency"),
            renews_at=_dt(row.get("current_period_end")),
        )
        key = f"mail:renewal:{row['provider_subscription_id']}:{row.get('current_period_end')}"
        if await _email_user(admin_db, row["user_id"], key, msg):
            sent["renewal"] += 1
    for row in await asyncio.to_thread(_monthly_active_sync, admin_db):
        started = _dt(row.get("started_at")) or _dt(row.get("created_at"))
        if not started:
            continue
        years = int((now - started).days // 365)
        if years < 1:
            continue
        msg = notices.yearly_reminder(
            amount_cents=row.get("amount_cents"), currency=row.get("currency"), interval=row.get("billing_interval")
        )
        key = f"mail:yearly:{row['provider_subscription_id']}:{years}"
        if await _email_user(admin_db, row["user_id"], key, msg):
            sent["yearly"] += 1
    return sent


async def reminder_loop() -> None:
    from app.dependencies import get_admin_db

    interval = max(300, int(settings.BILLING_REMINDER_INTERVAL_SECONDS or 3600))
    while True:
        try:
            sent = await run_reminders(get_admin_db())
            if any(sent.values()):
                logger.info("billing reminders sent: %s", sent)
        except Exception as e:  # noqa: BLE001 - next tick retries
            logger.warning("billing reminder sweep failed: %s", e, exc_info=True)
        await asyncio.sleep(interval)


# --- price-change notices (admin) -------------------------------------------------------------------

MIN_PRICE_NOTICE_DAYS = 30


def _on_price_sync(admin_db: Any, price_id: str) -> list[dict]:
    res = (
        admin_db.table(SUBS_TABLE)
        .select("*")
        .eq("provider", "stripe")
        .eq("price_id", price_id)
        .eq("cancel_at_period_end", False)
        .in_("status", sorted(entitlements.PAID_STATUSES))
        .execute()
    )
    return [r for r in (res.data or []) if in_mode(r)]


async def send_price_change_notices(
    admin_db: Any,
    price_id: str,
    new_amount_cents: int,
    effective: datetime,
    details: Optional[str] = None,
    now: Optional[datetime] = None,
) -> dict[str, int]:
    """Email every active subscriber on `price_id` about a price change. Run it at least
    30 days before moving anyone to the new price in Stripe (docs/BILLING.md)."""
    now = now or datetime.now(timezone.utc)
    if effective < now + timedelta(days=MIN_PRICE_NOTICE_DAYS):
        raise BillingError(400, f"Give at least {MIN_PRICE_NOTICE_DAYS} days' notice.")
    rows = await asyncio.to_thread(_on_price_sync, admin_db, price_id)
    sent = 0
    for row in rows:
        msg = notices.price_change(
            old_cents=row.get("amount_cents"),
            new_cents=new_amount_cents,
            currency=row.get("currency"),
            interval=row.get("billing_interval"),
            effective=effective,
            details=details,
        )
        key = f"mail:price:{row['provider_subscription_id']}:{price_id}:{new_amount_cents}:{effective.date().isoformat()}"
        if await _email_user(admin_db, row["user_id"], key, msg):
            sent += 1
    return {"subscribers": len(rows), "sent": sent}


# --- account deletion -------------------------------------------------------------------------------

def _deletion_rows_sync(admin_db: Any, user_id: str) -> list[dict]:
    return [r for r in _rows_sync(admin_db, user_id) if r.get("status") not in ("canceled", "incomplete_expired")]


def _is_test_api() -> bool:
    """A test-mode API, or one meant to be (staging with STRIPE_REQUIRE_TEST_MODE, even while
    its billing is off): it has no live key, so it can't cancel a live subscription."""
    return sc.test_mode() or bool(settings.STRIPE_REQUIRE_TEST_MODE)


def _live_rows_on_test_api_sync(admin_db: Any, user_id: str) -> bool:
    """The user has a live subscription that may still bill, and this API can't reach it."""
    return _is_test_api() and any(
        not entitlements.is_sandbox(r) and r.get("status") not in ENDED_STATUSES
        for r in _all_rows_sync(admin_db, user_id)
    )


async def _customer_subscription_ids(customer: str) -> list[str]:
    """Live subscriptions of a Stripe customer, including any whose webhook hasn't been
    stored yet."""
    res = await sc.request("GET", "/subscriptions", {"customer": customer, "status": "all", "limit": 100})
    return [
        s["id"]
        for s in (res.get("data") or [])
        if s.get("id") and s.get("status") not in ("canceled", "incomplete_expired")
    ]


async def stop_renewals_for_deletion(admin_db: Any, user_id: str) -> list[str]:
    """Step 1 of deleting an account, before the user is deleted: set every live web
    subscription to end at period end, so it never charges again even if a later step
    fails. Raises BillingError (503) if any can't be reached; the deletion must then stop,
    or a subscription could keep billing an account that no longer exists. Returns the ids
    for finish_cancellations_after_deletion."""
    if _is_test_api():
        try:
            live = await asyncio.to_thread(_live_rows_on_test_api_sync, admin_db, user_id)
        except Exception as e:  # noqa: BLE001
            logger.error("billing: couldn't check live subscriptions for user_id=%s: %s", user_id, e, exc_info=True)
            raise BillingError(503, "Couldn't check your subscription, so your account wasn't deleted. Try again.")
        if live:
            # Deleting here would leave a real subscription billing a deleted account.
            raise BillingError(
                409, "This is a test server and your account has a real subscription. Delete it in the Astraphe AI app."
            )
    if not sc.billing_enabled():
        return []
    try:
        rows = await asyncio.to_thread(_deletion_rows_sync, admin_db, user_id)
        all_rows = await stripe_rows(admin_db, user_id)
        ids = {r["provider_subscription_id"] for r in rows if r.get("provider_subscription_id")}
        for cust in {r.get("provider_customer_id") for r in all_rows if r.get("provider_customer_id")}:
            ids.update(await _customer_subscription_ids(cust))
        for sid in sorted(ids):
            try:
                await sc.request(
                    "POST",
                    f"/subscriptions/{sid}",
                    {"cancel_at_period_end": True},
                    idempotency_key=f"delete-account-stop-{sid}",
                )
            except sc.StripeError as e:
                if e.status != 404:
                    raise
    except BillingError:
        raise
    except Exception as e:  # noqa: BLE001
        logger.error("billing: couldn't stop renewals for user_id=%s: %s", user_id, e, exc_info=True)
        raise BillingError(503, "Couldn't cancel your subscription, so your account wasn't deleted. Try again.")
    return sorted(ids)


async def finish_cancellations_after_deletion(subscription_ids: list[str]) -> int:
    """Step 2, after the user is deleted: end the subscriptions now (Subscription Terms
    Section 5: deleting the account cancels a web subscription; no refund). Best effort:
    step 1 already stopped renewals. Returns how many were cancelled."""
    done = 0
    for sid in subscription_ids:
        try:
            await sc.request("DELETE", f"/subscriptions/{sid}", idempotency_key=f"delete-account-{sid}")
            done += 1
        except sc.StripeError as e:
            if e.status != 404:
                logger.error("billing: couldn't cancel %s after account deletion (won't renew): %s", sid, e)
    return done
