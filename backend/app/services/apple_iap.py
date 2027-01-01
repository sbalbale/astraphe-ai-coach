"""Apple in-app purchase (StoreKit 2 auto-renewable subscriptions) into the shared
`subscriptions` table and the account tier (services/entitlements.py, provider 'apple').

Two inputs, both Apple-signed JWS verified against Apple Root CA - G3 (apple_jws.py):

- The app posts `Transaction.jwsRepresentation` after a purchase, a restore, or when
  /upgrade opens (current entitlements). The caller must be the account the purchase was
  made for: the app sets `appAccountToken` = the Astraphe AI user id at purchase.
- App Store Server Notifications v2 (`signedPayload`), deduplicated by notificationUUID
  in billing_events, keep the row current (renewals, expiry, billing retry and grace
  period, refunds, auto-renew turned off).

A row is keyed by originalTransactionId. Each write carries the signedDate of what it
came from as `synced_at`; an older payload never overwrites a newer one, so retries and
out-of-order deliveries can't restore a stale status.

Apple is the merchant of record: it charges, collects sales tax, sends receipts and
renewal and price-increase notices, and handles cancellation (Settings → Apple ID →
Subscriptions). Astraphe AI can't cancel or refund an Apple subscription and sends no
billing email for it.

Sandbox transactions (App Review, TestFlight) are stored like production ones, with
environment = 'Sandbox', so the purchase flow works for review; entitlements.py lets them
grant Premium only to APPLE_IAP_SANDBOX_USER_IDS and founding.py never counts them.

Nothing here runs unless `enabled()` (APPLE_IAP_BUNDLE_ID plus a product id).
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Optional

from cryptography import x509

from app.config import settings
from app.services import apple_jws, entitlements, founding

logger = logging.getLogger(__name__)

SUBS_TABLE = entitlements.TABLE
EVENTS_TABLE = "billing_events"
PROVIDER = "apple"
PLAN_INTERVAL = {"monthly": "month", "annual": "year", "founding": "year"}
AUTO_RENEWABLE = "Auto-Renewable Subscription"
# App Store Server Notifications v2 data.status → subscriptions.status.
# Grace period keeps access (as Stripe's past_due does); billing retry without a grace
# period doesn't (Apple: the customer has no service until the payment goes through).
STATUS_BY_CODE = {1: "active", 2: "expired", 3: "billing_retry", 4: "past_due", 5: "revoked"}
# Notifications with no subscription state to store.
IGNORED_TYPES = frozenset({"TEST", "CONSUMPTION_REQUEST", "RENEWAL_EXTENSION", "EXTERNAL_PURCHASE_TOKEN"})
MANAGE_URL = "https://apps.apple.com/account/subscriptions"


class AppleIapError(Exception):
    def __init__(self, status_code: int, detail: str):
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


class Ignored(Exception):
    """A verified payload that isn't for this app's subscriptions (logged, acknowledged)."""


def enabled() -> bool:
    return bool(settings.APPLE_IAP_BUNDLE_ID and (settings.APPLE_IAP_PRODUCT_MONTHLY or settings.APPLE_IAP_PRODUCT_ANNUAL))


def configured_products() -> dict[str, str]:
    """product id → plan."""
    out = {}
    if settings.APPLE_IAP_PRODUCT_MONTHLY:
        out[settings.APPLE_IAP_PRODUCT_MONTHLY] = "monthly"
    if settings.APPLE_IAP_PRODUCT_ANNUAL:
        out[settings.APPLE_IAP_PRODUCT_ANNUAL] = "annual"
    if settings.APPLE_IAP_PRODUCT_FOUNDING:
        out[settings.APPLE_IAP_PRODUCT_FOUNDING] = founding.PLAN
    return out


def trusted_roots() -> Optional[Iterable[x509.Certificate]]:
    """None = the bundled Apple root. Tests patch this to their own CA."""
    return None


def verify(token: str) -> dict:
    try:
        return apple_jws.verify_jws(token, trusted_roots())
    except apple_jws.VerificationError as e:
        raise AppleIapError(400, f"Invalid App Store signature: {e}") from e


def allowed_environments() -> set[str]:
    return {"Production", "Sandbox"} if settings.APPLE_IAP_ALLOW_SANDBOX else {"Production"}


def check_app(fields: dict, *, app_apple_id: bool = False) -> str:
    """Refuse payloads for another app or a disallowed environment. Returns the environment."""
    if fields.get("bundleId") != settings.APPLE_IAP_BUNDLE_ID:
        raise AppleIapError(400, "This purchase is for a different app.")
    env = fields.get("environment")
    if env not in allowed_environments():
        raise AppleIapError(400, f"{env or 'Unknown'} purchases aren't accepted.")
    if app_apple_id and env == "Production" and settings.APPLE_IAP_APP_APPLE_ID:
        if fields.get("appAppleId") != settings.APPLE_IAP_APP_APPLE_ID:
            raise AppleIapError(400, "This notification is for a different app.")
    return str(env)


def _ms(value: Any) -> Optional[datetime]:
    if isinstance(value, (int, float)) and value > 0:
        return datetime.fromtimestamp(value / 1000, tz=timezone.utc)
    return None


def _iso(value: Any) -> Optional[str]:
    dt = _ms(value)
    return dt.isoformat() if dt else None


def account_token(txn: dict) -> Optional[str]:
    raw = txn.get("appAccountToken")
    if not raw:
        return None
    try:
        return str(uuid.UUID(str(raw)))
    except ValueError:
        return None


def derive_status(txn: dict, renewal: Optional[dict], status_code: Any, now: datetime) -> str:
    if txn.get("revocationDate"):
        return "revoked"
    status = STATUS_BY_CODE.get(status_code) if isinstance(status_code, int) else None
    if status is None:
        renewal = renewal or {}
        expires = _ms(txn.get("expiresDate"))
        grace = _ms(renewal.get("gracePeriodExpiresDate"))
        if expires and expires > now:
            status = "active"
        elif renewal.get("isInBillingRetryPeriod"):
            status = "past_due" if grace and grace > now else "billing_retry"
        else:
            status = "expired"
    if status == "active" and txn.get("offerType") == 1 and txn.get("offerDiscountType") == "FREE_TRIAL":
        status = "trialing"
    return status


def row_from_transaction(
    txn: dict, renewal: Optional[dict], status: str, plan: str, environment: str, signed_at: datetime
) -> dict:
    """Columns from Apple's payloads. user_id/athlete_id are added by the caller. Columns
    the payloads don't carry are left out so an update keeps what's stored."""
    expires = _iso(txn.get("expiresDate"))
    grace = _iso((renewal or {}).get("gracePeriodExpiresDate"))
    row: dict[str, Any] = {
        "provider": PROVIDER,
        "provider_subscription_id": str(txn["originalTransactionId"]),
        "status": status,
        "price_id": txn.get("productId"),
        "plan": plan,
        "billing_interval": PLAN_INTERVAL[plan],
        "current_period_end": grace if status == "past_due" and grace else expires,
        "trial_end": expires if status == "trialing" else None,
        "started_at": _iso(txn.get("originalPurchaseDate")),
        "canceled_at": _iso(txn.get("revocationDate")),
        "ended_at": expires if status == "expired" else _iso(txn.get("revocationDate")) if status == "revoked" else None,
        "environment": environment,
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "synced_at": signed_at.isoformat(),
    }
    # The regular price the subscription renews at, in milliunits of the currency. A
    # transaction bought with an offer (free trial: price 0) doesn't show it, so prefer
    # the renewal info's price and otherwise keep what's stored.
    renewal = renewal or {}
    if isinstance(renewal.get("renewalPrice"), int) and renewal["renewalPrice"] >= 0 and not renewal.get("offerType"):
        row["amount_cents"] = renewal["renewalPrice"] // 10
        row["currency"] = str(renewal.get("currency") or "USD").lower()
    elif isinstance(txn.get("price"), int) and txn["price"] >= 0 and not txn.get("offerType"):
        row["amount_cents"] = txn["price"] // 10
        row["currency"] = str(txn.get("currency") or "USD").lower()
    if renewal.get("autoRenewStatus") in (0, 1):
        row["cancel_at_period_end"] = renewal["autoRenewStatus"] == 0
    return row


# --- storage ---------------------------------------------------------------------------------------

def _is_fk_violation(e: Exception) -> bool:
    msg = str(e)
    return "23503" in msg or "foreign key" in msg.lower()


def _is_unique_violation(e: Exception) -> bool:
    msg = str(e)
    return "23505" in msg or "duplicate key" in msg.lower()


def _sub_query(admin_db: Any, original_id: str):
    return admin_db.table(SUBS_TABLE).select("*").eq("provider", PROVIDER).eq("provider_subscription_id", original_id)


CONSENT_FIELDS = ("consent_at", "consent_terms_version")
_CONFLICT = (
    "This App Store subscription belongs to a different Astraphe AI account. Sign in to that account to use it."
)


def _owner_for(prev: Optional[dict], token_user: Optional[str], claim_user: Optional[str]) -> Optional[str]:
    """Who a subscription belongs to. The account already linked to this
    originalTransactionId, else the purchase's appAccountToken, else the caller
    (`claim_user`, a signed-in user posting a purchase made without a token).

    Apple keeps the originalTransactionId when an Apple ID resubscribes in the same group,
    so a lapsed row moves to a new appAccountToken: account B buying after account A's
    subscription ended owns the new purchase."""
    if prev is None:
        return token_user or claim_user
    linked = prev.get("user_id")
    if token_user and token_user != linked and not entitlements.has_paid_status(prev):
        return token_user
    return linked


def _store_sync(
    admin_db: Any, row: dict, token_user: Optional[str], claim_user: Optional[str], consent: Optional[dict] = None
) -> tuple[Optional[dict], Optional[str]]:
    """Insert or update one Apple subscription (owner: see _owner_for). A caller who isn't
    the owner gets a 409: one App Store subscription unlocks one account. Returns (stored
    row, the previous owner if the row moved to another account)."""
    oid = row["provider_subscription_id"]
    for _attempt in range(3):
        prev_res = _sub_query(admin_db, oid).limit(1).execute()
        prev = prev_res.data[0] if prev_res.data else None
        owner = _owner_for(prev, token_user, claim_user)
        if not owner:
            logger.info("apple iap: %s has no appAccountToken and no linked account yet; not stored", oid)
            return None, None
        if claim_user and owner != claim_user:
            raise AppleIapError(409, _CONFLICT)
        moved_from = prev.get("user_id") if prev is not None and prev.get("user_id") != owner else None
        ath = admin_db.table("athletes").select("id").eq("user_id", owner).limit(1).execute()
        full = {**row, "user_id": owner, "athlete_id": ath.data[0].get("id") if ath.data else None}
        try:
            if prev is None:
                try:
                    admin_db.table(SUBS_TABLE).insert({**full, **(consent or {})}).execute()
                    return {**full, **(consent or {})}, None
                except Exception as e:  # noqa: BLE001
                    if not _is_unique_violation(e):
                        raise
                    continue  # another delivery inserted it first: re-read and re-check the owner
            update = dict(full) if moved_from else {k: v for k, v in full.items() if k not in ("user_id", "athlete_id")}
            q = (
                admin_db.table(SUBS_TABLE)
                .update(update)
                .eq("provider", PROVIDER)
                .eq("provider_subscription_id", oid)
                .lt("synced_at", row["synced_at"])
            )
            res = q.eq("user_id", prev.get("user_id")).execute() if prev.get("user_id") else q.execute()
        except Exception as e:  # noqa: BLE001
            if _is_fk_violation(e):
                logger.info("apple iap: user %s is gone; %s not stored", owner, oid)
                return None, None
            raise
        break
    else:
        raise RuntimeError(f"apple iap: {oid} kept changing while being stored")

    if consent:
        # The consent box ticked right before this purchase. Written whatever the order:
        # the purchase's notification often creates the row before the app posts.
        admin_db.table(SUBS_TABLE).update(consent).eq("provider", PROVIDER).eq(
            "provider_subscription_id", oid
        ).eq("user_id", owner).execute()
    if res.data:
        if moved_from:
            logger.info("apple iap: %s moved to a new account after it lapsed", oid)
        return {**prev, **full, **(consent or {})}, moved_from
    cur = _sub_query(admin_db, oid).limit(1).execute()
    stored = cur.data[0] if cur.data else None
    if stored and claim_user and stored.get("user_id") != claim_user:
        raise AppleIapError(409, _CONFLICT)
    return stored, None


async def apply_transaction(
    admin_db: Any,
    signed_transaction: str,
    *,
    signed_renewal: Optional[str] = None,
    status_code: Any = None,
    signed_at: Optional[datetime] = None,
    claim_user: Optional[str] = None,
    consent_terms_version: Optional[str] = None,
) -> Optional[dict]:
    """Verify a signed transaction (and renewal info), store it, update the tier.
    Returns the stored row, or None when there's no account to link it to."""
    txn = verify(signed_transaction)
    env = check_app(txn)
    if txn.get("type") != AUTO_RENEWABLE:
        raise Ignored(f"not a subscription ({txn.get('type')})")
    plan = configured_products().get(str(txn.get("productId") or ""))
    if not plan:
        raise Ignored(f"product {txn.get('productId')} isn't configured")
    if not txn.get("originalTransactionId"):
        raise AppleIapError(400, "The purchase has no original transaction id.")
    renewal = None
    if signed_renewal:
        renewal = verify(signed_renewal)
        if renewal.get("originalTransactionId") != txn.get("originalTransactionId"):
            raise AppleIapError(400, "Renewal info doesn't match the transaction.")
    now = datetime.now(timezone.utc)
    when = signed_at or apple_jws._signed_at(txn)
    status = derive_status(txn, renewal, status_code, now)
    row = row_from_transaction(txn, renewal, status, plan, env, when)
    # The separate auto-renewal consent box the app showed before Apple's sheet. Only the
    # purchase flow sends it (never a restore), so it belongs to this purchase.
    consent = (
        {"consent_at": now.isoformat(), "consent_terms_version": consent_terms_version}
        if consent_terms_version
        else None
    )
    stored, moved_from = await asyncio.to_thread(_store_sync, admin_db, row, account_token(txn), claim_user, consent)
    await founding.mark_paid(admin_db, stored)
    if stored and stored.get("user_id"):
        await entitlements.sync_user_entitlement(admin_db, stored["user_id"])
    if moved_from:
        await entitlements.sync_user_entitlement(admin_db, moved_from)
    return stored


# --- notifications ---------------------------------------------------------------------------------

def _claim_sync(admin_db: Any, key: str, kind: str) -> bool:
    try:
        admin_db.table(EVENTS_TABLE).insert({"event_id": key, "type": kind}).execute()
        return True
    except Exception as e:  # noqa: BLE001
        existing = admin_db.table(EVENTS_TABLE).select("event_id").eq("event_id", key).limit(1).execute()
        if existing.data:
            return False
        raise e


def _release_sync(admin_db: Any, key: str) -> None:
    try:
        admin_db.table(EVENTS_TABLE).delete().eq("event_id", key).execute()
    except Exception as e:  # noqa: BLE001
        logger.error("apple iap: couldn't release claim %s: %s", key, e, exc_info=True)


async def process_notification(admin_db: Any, signed_payload: str) -> bool:
    """Verify and apply one App Store Server Notification v2. Returns False for a repeat
    delivery. Raises AppleIapError(400) for a bad signature or another app's payload;
    anything else raised means "try again" (Apple retries a non-200)."""
    payload = verify(signed_payload)
    ntype = str(payload.get("notificationType") or "")
    nid = payload.get("notificationUUID")
    if not nid:
        raise AppleIapError(400, "Notification has no notificationUUID.")
    data = payload.get("data")
    if not isinstance(data, dict):
        # Summary notifications (RENEWAL_EXTENSION) and others with no app data.
        logger.info("apple iap: notification %s (%s) has no data; acknowledged", nid, ntype)
        return True
    try:
        check_app(data, app_apple_id=True)
    except AppleIapError as e:
        # Genuinely Apple-signed but not for this server (another app, or Sandbox with
        # APPLE_IAP_ALLOW_SANDBOX off): acknowledge, or Apple retries it for days.
        logger.warning("apple iap: notification %s (%s) not for this server: %s", nid, ntype, e.detail)
        return True
    key = f"apple:{nid}"
    if not await asyncio.to_thread(_claim_sync, admin_db, key, f"apple.{ntype}"[:60]):
        return False
    try:
        if ntype in IGNORED_TYPES or not data.get("signedTransactionInfo"):
            logger.info("apple iap: notification %s (%s/%s) acknowledged", nid, ntype, payload.get("subtype"))
            return True
        await apply_transaction(
            admin_db,
            data["signedTransactionInfo"],
            signed_renewal=data.get("signedRenewalInfo"),
            status_code=data.get("status"),
            signed_at=apple_jws._signed_at(payload),
        )
    except Ignored as e:
        logger.info("apple iap: notification %s (%s) ignored: %s", nid, ntype, e)
    except AppleIapError:
        # A verified notification whose inner payload is bad won't get better on retry.
        logger.warning("apple iap: notification %s (%s) refused", nid, ntype, exc_info=True)
    except Exception:
        await asyncio.to_thread(_release_sync, admin_db, key)
        raise
    return True


# --- reading -----------------------------------------------------------------------------------------

def _rows_sync(admin_db: Any, user_id: str) -> list[dict]:
    res = admin_db.table(SUBS_TABLE).select("*").eq("user_id", user_id).eq("provider", PROVIDER).execute()
    return list(res.data or [])


async def apple_rows(admin_db: Any, user_id: str) -> list[dict]:
    return await asyncio.to_thread(_rows_sync, admin_db, user_id)


# --- expiry sweep ------------------------------------------------------------------------------------

def _stale_sync(admin_db: Any, cutoff: datetime) -> list[dict]:
    res = (
        admin_db.table(SUBS_TABLE)
        .select("*")
        .eq("provider", PROVIDER)
        .in_("status", sorted(entitlements.PAID_STATUSES))
        .lt("current_period_end", cutoff.isoformat())
        .limit(500)
        .execute()
    )
    return list(res.data or [])


def _expire_sync(admin_db: Any, row: dict) -> bool:
    # synced_at stays as it is: this isn't a read from Apple, so any later-signed payload
    # (a delayed renewal notification, the app re-sending the renewed transaction) still
    # wins. The eq on synced_at skips a row that a payload updated meanwhile.
    q = (
        admin_db.table(SUBS_TABLE)
        .update({"status": "expired", "ended_at": row.get("current_period_end"), "updated_at": datetime.now(timezone.utc).isoformat()})
        .eq("provider", PROVIDER)
        .eq("provider_subscription_id", row["provider_subscription_id"])
        .in_("status", sorted(entitlements.PAID_STATUSES))
    )
    if row.get("synced_at"):
        q = q.eq("synced_at", row["synced_at"])
    return bool(q.execute().data)


async def expire_stale(admin_db: Any, now: Optional[datetime] = None) -> int:
    """Mark paid Apple rows expired once their period ended APPLE_IAP_EXPIRY_GRACE_HOURS
    ago with no renewal, and drop the tier. Returns how many were expired."""
    now = now or datetime.now(timezone.utc)
    cutoff = now - timedelta(hours=max(1, int(settings.APPLE_IAP_EXPIRY_GRACE_HOURS)))
    done = 0
    for row in await asyncio.to_thread(_stale_sync, admin_db, cutoff):
        if await asyncio.to_thread(_expire_sync, admin_db, row):
            done += 1
            logger.info("apple iap: %s expired (no renewal by %s)", row.get("provider_subscription_id"), row.get("current_period_end"))
            await entitlements.sync_user_entitlement(admin_db, row["user_id"])
    return done


async def expiry_loop() -> None:
    from app.dependencies import get_admin_db

    interval = max(300, int(settings.BILLING_REMINDER_INTERVAL_SECONDS or 3600))
    while True:
        try:
            await expire_stale(get_admin_db())
        except Exception as e:  # noqa: BLE001 - next tick retries
            logger.warning("apple iap expiry sweep failed: %s", e, exc_info=True)
        await asyncio.sleep(interval)
