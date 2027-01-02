"""Web subscriptions (Stripe). Off unless STRIPE_* is configured: then /status says
enabled=false and every other route answers 404, and /upgrade keeps the trial / premium
request flow. See services/stripe_billing.py and docs/BILLING.md."""

from __future__ import annotations

import logging
from datetime import date, datetime, time, timezone
from typing import Any, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from app.config import settings
from app.dependencies import action_rate_limit, get_admin_db
from app.routers.account import get_current_auth_user
from app.routers.admin import get_admin_user
from app.services import entitlements, founding
from app.services import stripe_billing as sb
from app.services import stripe_client as sc
from app.services.billing_notices import SUBSCRIPTION_TERMS_URL

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/v1/billing", tags=["Billing"])
WEBHOOK_PATH = "/stripe/webhook"


def _require_enabled() -> None:
    if not sc.billing_enabled():
        raise HTTPException(status_code=404, detail="Web billing isn't available.")


def _raise(e: sb.BillingError):
    raise HTTPException(status_code=e.status_code, detail=e.detail)


class CheckoutBody(BaseModel):
    plan: Literal["monthly", "annual", "founding"]
    # The separate, unticked "I agree to automatic renewal" box (CA Bus. & Prof. Code 17602).
    consent: bool = False
    # The payer acknowledgment box (status.payer_ack_text): an adult, or the parent or
    # guardian of a minor account holder, agrees to the Subscription Terms.
    payer_ack: bool = False
    terms_version: str = Field(default="", max_length=40)


class PriceChangeBody(BaseModel):
    price_id: str = Field(min_length=3, max_length=255)
    new_amount_cents: int = Field(gt=0, lt=10_000_000)
    effective_date: date
    details: Optional[str] = Field(default=None, max_length=1000)


@router.get("/status")
async def billing_status(user: Any = Depends(get_current_auth_user), admin_db: Any = Depends(get_admin_db)):
    """What /upgrade needs to offer a web subscription: plans with live prices, the card
    trial (if any), the current subscription and the terms version to consent to."""
    if not sc.billing_enabled():
        return {"status": "success", "enabled": False}
    if sc.test_mode() and not entitlements.is_sandbox_tester(user.id, "stripe"):
        # A staging (test-mode) API offers nothing to accounts that aren't test accounts.
        return {"status": "success", "enabled": False, "test_mode": True}
    meta = getattr(user, "app_metadata", None) or {}
    plans = []
    spots = None
    for plan, price_id in sb.configured_prices().items():
        if plan == founding.PLAN:
            try:
                spots = await founding.availability(admin_db, user.id)
            except Exception as e:  # noqa: BLE001 - not offered when the count can't be read
                logger.warning("billing: founding availability failed: %s", e)
                spots = None
            if not founding.public(spots):
                continue
        try:
            p = await sb.get_price(price_id)
        except (sc.StripeError, sb.BillingError) as e:
            logger.warning("billing: price %s unavailable: %s", price_id, e)
            continue
        plans.append({"plan": plan, **{k: p[k] for k in ("amount_cents", "currency", "interval")}})
    try:
        row = sb.current_row(await sb.stripe_rows(admin_db, user.id))
    except Exception as e:  # noqa: BLE001
        logger.warning("billing: subscription read failed user_id=%s: %s", user.id, e)
        raise HTTPException(status_code=503, detail="Couldn't load your subscription. Try again.")
    try:
        role = await sb.payer_role(admin_db, user.id)
    except Exception as e:  # noqa: BLE001 - the adult wording also covers a parent or guardian
        logger.warning("billing: payer role read failed user_id=%s: %s", user.id, e)
        role = "adult_or_guardian"
    offered = {p["plan"] for p in plans}
    return {
        "status": "success",
        "enabled": bool(plans),
        "plans": plans,
        "trial_days": sb.trial_days_for(meta),
        "subscription": sb.public_subscription(row),
        "terms_version": settings.BILLING_TERMS_VERSION,
        "terms_url": SUBSCRIPTION_TERMS_URL,
        # Shown next to the "founding" plan only while this account can still buy one.
        "founding": founding.public(spots) if founding.PLAN in offered else None,
        "payer_ack_role": role,
        "payer_ack_text": sb.PAYER_ACK_TEXT[role],
        # Stripe test mode: test cards only, no real money (docs/PAYMENTS_TESTING.md).
        "test_mode": sc.test_mode(),
    }


@router.post(
    "/checkout",
    dependencies=[
        Depends(action_rate_limit("billing_checkout", 10, 3600, "Too many attempts. Try again in an hour."))
    ],
)
async def start_checkout(
    body: CheckoutBody, user: Any = Depends(get_current_auth_user), admin_db: Any = Depends(get_admin_db)
):
    """A Stripe Checkout URL for the chosen plan. Requires the renewal-terms consent."""
    _require_enabled()
    try:
        url = await sb.create_checkout(
            admin_db, user, body.plan, body.consent, body.terms_version, payer_ack=body.payer_ack
        )
    except sb.BillingError as e:
        _raise(e)
    except sc.StripeError as e:
        logger.warning("billing: checkout failed user_id=%s: %s", user.id, e)
        raise HTTPException(status_code=502, detail="Couldn't start checkout. Try again.")
    return {"status": "success", "url": url}


@router.post(
    "/portal",
    dependencies=[Depends(action_rate_limit("billing_portal", 30, 3600, "Too many attempts. Try again later."))],
)
async def open_portal(user: Any = Depends(get_current_auth_user), admin_db: Any = Depends(get_admin_db)):
    """A Stripe Customer Portal URL: update card, switch plan, cancel in one click."""
    _require_enabled()
    try:
        url = await sb.create_portal(admin_db, user)
    except sb.BillingError as e:
        _raise(e)
    except sc.StripeError as e:
        logger.warning("billing: portal failed user_id=%s: %s", user.id, e)
        raise HTTPException(status_code=502, detail="Couldn't open subscription management. Try again.")
    return {"status": "success", "url": url}


@router.post(WEBHOOK_PATH, include_in_schema=False)
async def stripe_webhook(request: Request, admin_db: Any = Depends(get_admin_db)):
    """Signed Stripe events. 400 on a bad signature; 500 makes Stripe retry. An event of the
    other Stripe mode (livemode) is acknowledged and ignored."""
    _require_enabled()
    payload = await request.body()
    try:
        event = sc.verify_webhook(payload, request.headers.get("stripe-signature"), settings.STRIPE_WEBHOOK_SECRET)
    except ValueError as e:
        logger.info("billing webhook rejected: %s", e)
        raise HTTPException(status_code=400, detail="Invalid signature")
    if not sc.event_mode_matches(event):
        # A test-mode event at a live API or the reverse: a misrouted webhook endpoint. It
        # will never apply here, so answer 2xx (no pointless retries) and log it loudly.
        logger.error(
            "billing webhook %s (%s) ignored: livemode=%r but this API uses a %s key. Check the "
            "webhook endpoint URL in the Stripe Dashboard (docs/PAYMENTS_TESTING.md).",
            event.get("id"),
            event.get("type"),
            event.get("livemode"),
            sc.key_mode(),
        )
        return {"received": True, "ignored": "livemode_mismatch"}
    try:
        fresh = await sb.process_webhook(admin_db, event)
    except Exception as e:  # noqa: BLE001
        logger.error("billing webhook %s (%s) failed: %s", event.get("id"), event.get("type"), e, exc_info=True)
        raise HTTPException(status_code=500, detail="Webhook processing failed")
    return {"received": True, "duplicate": not fresh}


@router.post("/admin/price-change-notice")
async def price_change_notice(
    body: PriceChangeBody, _admin: dict = Depends(get_admin_user), admin_db: Any = Depends(get_admin_db)
):
    """Email every active subscriber on a price about an upcoming price change (at least
    30 days ahead). Doesn't change any price in Stripe."""
    _require_enabled()
    effective = datetime.combine(body.effective_date, time(0, 0), tzinfo=timezone.utc)
    try:
        out = await sb.send_price_change_notices(
            admin_db, body.price_id, body.new_amount_cents, effective, body.details
        )
    except sb.BillingError as e:
        _raise(e)
    return {"status": "success", **out}
