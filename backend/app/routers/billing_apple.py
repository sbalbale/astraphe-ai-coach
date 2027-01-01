"""Apple in-app purchase (StoreKit 2) for the iOS app. Off unless APPLE_IAP_* is
configured: /status then says enabled=false and every other route answers 404.
See services/apple_iap.py and docs/BILLING.md."""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from app.config import settings
from app.dependencies import action_rate_limit, get_admin_db
from app.routers.account import get_current_auth_user
from app.services import apple_iap, founding
from app.services import stripe_billing as sb
from app.services import stripe_client as sc
from app.services.billing_notices import SUBSCRIPTION_TERMS_URL
from app.services.tiers import user_effective_tier

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/v1/billing/apple", tags=["Billing"])
NOTIFICATION_PATH = "/notifications"
MAX_TRANSACTIONS = 20


def _require_enabled() -> None:
    if not apple_iap.enabled():
        raise HTTPException(status_code=404, detail="In-app purchase isn't available.")


class TransactionsBody(BaseModel):
    # Transaction.jwsRepresentation from StoreKit 2 (a purchase, a restore, or current
    # entitlements). Each is verified against Apple's root certificate.
    signed_transactions: list[str] = Field(min_length=1, max_length=MAX_TRANSACTIONS)
    # Set after a purchase: the user ticked the separate auto-renewal consent box for
    # these terms (CA Bus. & Prof. Code 17602). Stored on a newly created row only.
    consent: bool = False
    terms_version: str = Field(default="", max_length=40)


class NotificationBody(BaseModel):
    signedPayload: str = Field(min_length=10, max_length=apple_iap.apple_jws.MAX_JWS_BYTES)


def _public(row: Any) -> Any:
    out = sb.public_subscription(row)
    if out is not None:
        out["manage_url"] = apple_iap.MANAGE_URL
    return out


@router.get("/status")
async def apple_status(user: Any = Depends(get_current_auth_user), admin_db: Any = Depends(get_admin_db)):
    """What the iOS app needs to sell Premium: product ids, the token to tag a purchase
    with (the user id, StoreKit appAccountToken), the current Apple subscription, and
    whether to show the US-only "Subscribe on the web" link."""
    if not apple_iap.enabled():
        return {"status": "success", "enabled": False}
    try:
        row = sb.current_row(await apple_iap.apple_rows(admin_db, user.id))
    except Exception as e:  # noqa: BLE001
        logger.warning("apple iap: subscription read failed user_id=%s: %s", user.id, e)
        raise HTTPException(status_code=503, detail="Couldn't load your subscription. Try again.")
    web_link = bool(settings.APPLE_IAP_WEB_LINK_ENABLED and sc.billing_enabled())
    products = [{"plan": plan, "product_id": pid} for pid, plan in apple_iap.configured_products().items()]
    spots = None
    if any(p["plan"] == founding.PLAN for p in products):
        try:
            spots = founding.public(await founding.availability(admin_db, user.id))
        except Exception as e:  # noqa: BLE001 - not offered when the count can't be read
            logger.warning("apple iap: founding availability failed: %s", e)
        if not spots:
            products = [p for p in products if p["plan"] != founding.PLAN]
    return {
        "status": "success",
        "enabled": True,
        "products": products,
        # Shown next to the founding product only while this account can still buy one.
        "founding": spots,
        "app_account_token": user.id,
        "subscription": _public(row),
        "manage_url": apple_iap.MANAGE_URL,
        "terms_url": SUBSCRIPTION_TERMS_URL,
        "terms_version": settings.BILLING_TERMS_VERSION,
        # The app shows it only when StoreKit reports the US storefront.
        "web_subscribe_url": settings.APPLE_IAP_WEB_SUBSCRIBE_URL if web_link else None,
    }


@router.post(
    "/transactions",
    dependencies=[Depends(action_rate_limit("apple_iap_sync", 60, 3600, "Too many attempts. Try again later."))],
)
async def sync_transactions(
    body: TransactionsBody, user: Any = Depends(get_current_auth_user), admin_db: Any = Depends(get_admin_db)
):
    """Link and store StoreKit 2 transactions for the signed-in user (after a purchase or
    Restore Purchases). A subscription bought for another Astraphe AI account is refused."""
    _require_enabled()
    linked, ignored, conflicts = 0, 0, 0
    first_error: apple_iap.AppleIapError | None = None
    for jws in body.signed_transactions:
        try:
            row = await apple_iap.apply_transaction(
                admin_db,
                jws,
                claim_user=user.id,
                consent_terms_version=(body.terms_version or settings.BILLING_TERMS_VERSION) if body.consent else None,
            )
        except apple_iap.Ignored as e:
            logger.info("apple iap: transaction ignored user_id=%s: %s", user.id, e)
            ignored += 1
            continue
        except apple_iap.AppleIapError as e:
            logger.info("apple iap: transaction refused user_id=%s: %s", user.id, e.detail)
            conflicts += e.status_code == 409
            first_error = first_error or e
            continue
        except Exception as e:  # noqa: BLE001
            logger.error("apple iap: transaction sync failed user_id=%s: %s", user.id, e, exc_info=True)
            raise HTTPException(status_code=503, detail="Couldn't confirm your purchase. Try Restore Purchases in a moment.")
        if row:
            linked += 1
    if not linked and first_error is not None:
        raise HTTPException(status_code=first_error.status_code, detail=first_error.detail)
    try:
        row = sb.current_row(await apple_iap.apple_rows(admin_db, user.id))
        got = admin_db.auth.admin.get_user_by_id(user.id)
        tier = user_effective_tier(getattr(got, "user", None) or got)
    except Exception as e:  # noqa: BLE001
        logger.warning("apple iap: status read failed user_id=%s: %s", user.id, e)
        row, tier = None, None
    return {
        "status": "success",
        "linked": linked,
        "ignored": ignored,
        "conflicts": conflicts,
        "subscription": _public(row),
        "tier": tier,
    }


@router.post(NOTIFICATION_PATH, include_in_schema=False)
async def app_store_notification(request: Request, admin_db: Any = Depends(get_admin_db)):
    """App Store Server Notifications v2. 400 on a bad signature or another app's
    payload; 500 makes Apple retry."""
    _require_enabled()
    try:
        body = NotificationBody.model_validate_json(await request.body())
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid body")
    try:
        fresh = await apple_iap.process_notification(admin_db, body.signedPayload)
    except apple_iap.AppleIapError as e:
        logger.info("apple notification rejected: %s", e.detail)
        raise HTTPException(status_code=400, detail="Invalid notification")
    except Exception as e:  # noqa: BLE001
        logger.error("apple notification failed: %s", e, exc_info=True)
        raise HTTPException(status_code=500, detail="Notification processing failed")
    return {"received": True, "duplicate": not fresh}
