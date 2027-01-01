"""Apple in-app purchase (StoreKit 2): JWS/x5c verification, the /v1/billing/apple router
end to end (status, transaction sync with appAccountToken linking, signed App Store
Server Notifications v2 with dedupe and ordering), and the expiry sweep.

Payloads are signed with a throwaway test CA built here (root → intermediate with Apple's
WWDR marker OID → leaf with the receipt-signing OID). Production verifies against the
bundled Apple Root CA - G3 instead; a test asserts that root loads and that the test
chain is refused by it."""
from __future__ import annotations

import asyncio
import base64
import json
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from cryptography.hazmat.primitives.serialization import Encoding
from cryptography.x509.oid import NameOID
from fastapi.testclient import TestClient

from app.config import settings
from app.dependencies import get_admin_db, get_current_athlete
from app.main import app
from app.routers import account as account_router
from app.services import apple_iap, apple_jws
from tests.test_billing import _Db, _user

UID = str(uuid.UUID("11111111-2222-4333-8444-555555555555"))
OTHER = str(uuid.UUID("99999999-2222-4333-8444-555555555555"))
BUNDLE = "com.astraphe.coach"
MONTHLY = "com.astraphe.premium.monthly"
ANNUAL = "com.astraphe.premium.annual"
NOW = datetime.now(timezone.utc)


def _ms(dt: datetime) -> int:
    return int(dt.timestamp() * 1000)


# --- test CA -------------------------------------------------------------------------------------

def _name(cn: str) -> x509.Name:
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)])


def _cert(subject, issuer, key, signer, *, ca: bool, ext_oid=None, start=None, end=None):
    b = (
        x509.CertificateBuilder()
        .subject_name(_name(subject))
        .issuer_name(_name(issuer))
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(start or NOW - timedelta(days=365))
        .not_valid_after(end or NOW + timedelta(days=365))
        .add_extension(x509.BasicConstraints(ca=ca, path_length=None), critical=True)
    )
    if ext_oid is not None:
        b = b.add_extension(x509.UnrecognizedExtension(ext_oid, b"\x05\x00"), critical=False)
    return b.sign(signer, hashes.SHA256())


class _CA:
    def __init__(self, *, leaf_oid=True, int_oid=True, leaf_end=None):
        self.root_key = ec.generate_private_key(ec.SECP384R1())
        self.int_key = ec.generate_private_key(ec.SECP384R1())
        self.leaf_key = ec.generate_private_key(ec.SECP256R1())
        self.root = _cert("Test Root", "Test Root", self.root_key, self.root_key, ca=True)
        self.intermediate = _cert(
            "Test WWDR", "Test Root", self.int_key, self.root_key, ca=True,
            ext_oid=apple_jws.OID_WWDR_INTERMEDIATE if int_oid else None,
        )
        self.leaf = _cert(
            "Test Signing", "Test WWDR", self.leaf_key, self.int_key, ca=False,
            ext_oid=apple_jws.OID_RECEIPT_SIGNING if leaf_oid else None, end=leaf_end,
        )

    def sign(self, payload: dict, *, chain=None, alg="ES256", key=None) -> str:
        chain = chain or [self.leaf, self.intermediate, self.root]
        header = {"alg": alg, "x5c": [base64.b64encode(c.public_bytes(Encoding.DER)).decode() for c in chain]}
        enc = lambda o: base64.urlsafe_b64encode(json.dumps(o).encode()).rstrip(b"=").decode()  # noqa: E731
        signing_input = f"{enc(header)}.{enc(payload)}"
        der = (key or self.leaf_key).sign(signing_input.encode(), ec.ECDSA(hashes.SHA256()))
        r, s = decode_dss_signature(der)
        sig = r.to_bytes(32, "big") + s.to_bytes(32, "big")
        return f"{signing_input}.{base64.urlsafe_b64encode(sig).rstrip(b'=').decode()}"


CA = _CA()


def _txn(oid="2000000000000001", *, token=UID, product=MONTHLY, expires=None, signed=None, **kw) -> dict:
    out = {
        "transactionId": kw.pop("transactionId", oid),
        "originalTransactionId": oid,
        "bundleId": BUNDLE,
        "productId": product,
        "type": "Auto-Renewable Subscription",
        "purchaseDate": _ms(NOW - timedelta(days=1)),
        "originalPurchaseDate": _ms(NOW - timedelta(days=1)),
        "expiresDate": _ms(expires or NOW + timedelta(days=29)),
        "environment": "Production",
        "signedDate": _ms(signed or NOW),
        "price": 9990,
        "currency": "USD",
        "storefront": "USA",
    }
    if token:
        out["appAccountToken"] = token
    out.update(kw)
    return out


def _notification(ntype, txn: dict, *, nid=None, status=1, renewal=None, signed=None, subtype=None, **data_kw):
    data = {
        "bundleId": BUNDLE,
        "environment": "Production",
        "appAppleId": 1234567890,
        "signedTransactionInfo": CA.sign(txn),
        "status": status,
        **data_kw,
    }
    if renewal is not None:
        data["signedRenewalInfo"] = CA.sign({"originalTransactionId": txn["originalTransactionId"], "signedDate": txn["signedDate"], **renewal})
    payload = {
        "notificationType": ntype,
        "notificationUUID": nid or str(uuid.uuid4()),
        "data": data,
        "version": "2.0",
        "signedDate": _ms(signed or NOW),
    }
    if subtype:
        payload["subtype"] = subtype
    return {"signedPayload": CA.sign(payload)}


# --- fixtures ------------------------------------------------------------------------------------

def _configure(monkeypatch, *, stripe=False):
    monkeypatch.setattr(settings, "APPLE_IAP_BUNDLE_ID", BUNDLE)
    monkeypatch.setattr(settings, "APPLE_IAP_PRODUCT_MONTHLY", MONTHLY)
    monkeypatch.setattr(settings, "APPLE_IAP_PRODUCT_ANNUAL", ANNUAL)
    monkeypatch.setattr(settings, "APPLE_IAP_APP_APPLE_ID", 1234567890)
    monkeypatch.setattr(settings, "APPLE_IAP_ALLOW_SANDBOX", True)
    monkeypatch.setattr(settings, "APPLE_IAP_SANDBOX_USER_IDS", "")
    monkeypatch.setattr(apple_iap, "trusted_roots", lambda: [CA.root])
    if stripe:
        monkeypatch.setattr(settings, "STRIPE_SECRET_KEY", "sk_test_x")
        monkeypatch.setattr(settings, "STRIPE_WEBHOOK_SECRET", "whsec_x")
        monkeypatch.setattr(settings, "STRIPE_PRICE_MONTHLY", "price_monthly")
    else:
        monkeypatch.setattr(settings, "STRIPE_SECRET_KEY", None)


def _client(monkeypatch, db, users, uid=UID):
    async def _noop(_uid):
        return None

    import app.dependencies as deps

    monkeypatch.setattr(deps, "invalidate_user_config", _noop)
    app.dependency_overrides[account_router.get_current_auth_user] = lambda: users[uid]
    app.dependency_overrides[get_current_athlete] = lambda: "ath-1"
    app.dependency_overrides[get_admin_db] = lambda: db
    return TestClient(app)


@pytest.fixture
def apple(monkeypatch):
    _configure(monkeypatch)
    users = {
        UID: _user(UID, meta={"tier": "free", "trial_used": True}),
        OTHER: _user(OTHER, meta={"tier": "free", "trial_used": True}),
    }
    db = _Db(users)
    db.rows["athletes"] = [{"id": "ath-1", "user_id": UID, "tier": "free"}, {"id": "ath-2", "user_id": OTHER, "tier": "free"}]
    with _client(monkeypatch, db, users) as c:
        c.db, c.users = db, users
        yield c
    app.dependency_overrides = {}


def _subs(c):
    return [r for r in c.db.rows.get("subscriptions", []) if r["provider"] == "apple"]


# --- apple_jws -----------------------------------------------------------------------------------

def test_bundled_apple_root_loads_and_rejects_test_chain():
    apple_jws.apple_roots.cache_clear()
    roots = apple_jws.apple_roots()
    assert "CN=Apple Root CA - G3" in roots[0].subject.rfc4514_string()
    with pytest.raises(apple_jws.VerificationError, match="trusted Apple root"):
        apple_jws.verify_jws(CA.sign(_txn()))


def test_verify_jws_accepts_valid_chain():
    assert apple_jws.verify_jws(CA.sign(_txn()), [CA.root])["productId"] == MONTHLY


@pytest.mark.parametrize(
    "make",
    [
        # payload swapped after signing
        lambda: (lambda t: ".".join([t.split(".")[0], CA.sign(_txn(product=ANNUAL)).split(".")[1], t.split(".")[2]]))(CA.sign(_txn())),
        # signed by a key that isn't the leaf's
        lambda: CA.sign(_txn(), key=ec.generate_private_key(ec.SECP256R1())),
        # alg confusion
        lambda: CA.sign(_txn(), alg="none"),
        # chain without the intermediate
        lambda: CA.sign(_txn(), chain=[CA.leaf, CA.root]),
        # another CA's chain, ending at a root we don't trust
        lambda: _CA().sign(_txn()),
        # intermediate / leaf without Apple's marker OIDs
        lambda: (lambda ca: ca.sign(_txn(), chain=[ca.leaf, ca.intermediate, CA.root]))(_CA(int_oid=False)),
        lambda: "a.b",
        lambda: "",
    ],
)
def test_verify_jws_rejects(make):
    with pytest.raises(apple_jws.VerificationError):
        apple_jws.verify_jws(make(), [CA.root])


def test_verify_jws_rejects_missing_oids_and_expired_leaf():
    no_leaf_oid = _CA(leaf_oid=False)
    with pytest.raises(apple_jws.VerificationError, match="signing certificate"):
        apple_jws.verify_jws(no_leaf_oid.sign(_txn()), [no_leaf_oid.root])
    no_int_oid = _CA(int_oid=False)
    with pytest.raises(apple_jws.VerificationError, match="WWDR"):
        apple_jws.verify_jws(no_int_oid.sign(_txn()), [no_int_oid.root])
    old = _CA(leaf_end=NOW - timedelta(days=1))
    with pytest.raises(apple_jws.VerificationError, match="not valid"):
        apple_jws.verify_jws(old.sign(_txn()), [old.root])
    # signed while the leaf was still valid: accepted (Apple's library checks at signedDate)
    assert apple_jws.verify_jws(old.sign(_txn(signed=NOW - timedelta(days=2))), [old.root])


# --- status derivation ---------------------------------------------------------------------------

def test_derive_status():
    d = apple_iap.derive_status
    assert d(_txn(), None, None, NOW) == "active"
    assert d(_txn(expires=NOW - timedelta(hours=1)), None, None, NOW) == "expired"
    assert d(_txn(revocationDate=_ms(NOW)), None, 1, NOW) == "revoked"
    assert d(_txn(offerType=1, offerDiscountType="FREE_TRIAL"), None, 1, NOW) == "trialing"
    assert d(_txn(), None, 4, NOW) == "past_due"
    assert d(_txn(), None, 3, NOW) == "billing_retry"
    grace = {"isInBillingRetryPeriod": True, "gracePeriodExpiresDate": _ms(NOW + timedelta(days=3))}
    assert d(_txn(expires=NOW - timedelta(hours=1)), grace, None, NOW) == "past_due"


# --- router: off ---------------------------------------------------------------------------------

def test_disabled_without_config(monkeypatch):
    monkeypatch.setattr(settings, "APPLE_IAP_BUNDLE_ID", None)
    users = {UID: _user(UID)}
    with _client(monkeypatch, _Db(users), users) as c:
        assert c.get("/v1/billing/apple/status").json() == {"status": "success", "enabled": False}
        assert c.post("/v1/billing/apple/transactions", json={"signed_transactions": ["x"]}).status_code == 404
        assert c.post("/v1/billing/apple/notifications", json={"signedPayload": "x" * 20}).status_code == 404
    app.dependency_overrides = {}


# --- router: status ------------------------------------------------------------------------------

def test_status(apple):
    r = apple.get("/v1/billing/apple/status").json()
    assert r["enabled"] is True
    assert {p["product_id"]: p["plan"] for p in r["products"]} == {MONTHLY: "monthly", ANNUAL: "annual"}
    assert r["app_account_token"] == UID
    assert r["subscription"] is None
    assert r["web_subscribe_url"] is None  # no web billing → no link-out
    assert r["manage_url"] == apple_iap.MANAGE_URL


def test_status_web_link_needs_web_billing_and_flag(apple, monkeypatch):
    _configure(monkeypatch, stripe=True)
    assert apple.get("/v1/billing/apple/status").json()["web_subscribe_url"] == settings.APPLE_IAP_WEB_SUBSCRIBE_URL
    monkeypatch.setattr(settings, "APPLE_IAP_WEB_LINK_ENABLED", False)
    assert apple.get("/v1/billing/apple/status").json()["web_subscribe_url"] is None


# --- router: transactions ------------------------------------------------------------------------

def test_purchase_links_and_grants_premium(apple):
    r = apple.post("/v1/billing/apple/transactions", json={"signed_transactions": [CA.sign(_txn())]})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["linked"] == 1 and body["tier"] == "premium"
    assert body["subscription"]["status"] == "active" and body["subscription"]["provider"] == "apple"
    assert body["subscription"]["amount_cents"] == 999 and body["subscription"]["interval"] == "month"
    (row,) = _subs(apple)
    assert row["user_id"] == UID and row["athlete_id"] == "ath-1"
    assert row["provider_subscription_id"] == "2000000000000001" and row["environment"] == "Production"
    meta = apple.users[UID].app_metadata
    assert meta["tier"] == "premium" and meta["premium_source"] == "apple"
    assert apple.db.rows["athletes"][0]["tier"] == "premium"
    # Re-sending the same transaction (restore) changes nothing and stays linked.
    again = apple.post("/v1/billing/apple/transactions", json={"signed_transactions": [CA.sign(_txn())]})
    assert again.status_code == 200 and len(_subs(apple)) == 1


def test_purchase_for_another_account_is_refused(apple):
    r = apple.post("/v1/billing/apple/transactions", json={"signed_transactions": [CA.sign(_txn(token=OTHER))]})
    assert r.status_code == 409
    assert _subs(apple) == []
    assert apple.users[UID].app_metadata["tier"] == "free"


def test_already_linked_subscription_cant_move_accounts(apple):
    apple.post("/v1/billing/apple/transactions", json={"signed_transactions": [CA.sign(_txn(token=None))]})
    assert _subs(apple)[0]["user_id"] == UID  # no token: linked to the caller
    app.dependency_overrides[account_router.get_current_auth_user] = lambda: apple.users[OTHER]
    r = apple.post(
        "/v1/billing/apple/transactions",
        json={"signed_transactions": [CA.sign(_txn(token=None, signed=NOW + timedelta(seconds=5)))]},
    )
    assert r.status_code == 409
    assert apple.users[OTHER].app_metadata["tier"] == "free"
    assert _subs(apple)[0]["user_id"] == UID


@pytest.mark.parametrize(
    "txn, code",
    [
        (_txn(bundleId="com.other.app"), 400),
        (_txn(environment="Xcode"), 400),
    ],
)
def test_transaction_for_other_app_or_env_refused(apple, txn, code):
    r = apple.post("/v1/billing/apple/transactions", json={"signed_transactions": [CA.sign(txn)]})
    assert r.status_code == code
    assert _subs(apple) == []


def test_sandbox_only_when_allowed(apple, monkeypatch):
    monkeypatch.setattr(settings, "APPLE_IAP_ALLOW_SANDBOX", False)
    sandbox = CA.sign(_txn(environment="Sandbox"))
    assert apple.post("/v1/billing/apple/transactions", json={"signed_transactions": [sandbox]}).status_code == 400
    monkeypatch.setattr(settings, "APPLE_IAP_ALLOW_SANDBOX", True)
    r = apple.post("/v1/billing/apple/transactions", json={"signed_transactions": [sandbox]})
    assert r.status_code == 200 and r.json()["linked"] == 1
    assert _subs(apple)[0]["environment"] == "Sandbox"
    # Stored (App Review's purchase flow works) but nobody paid: no Premium by default.
    assert r.json()["tier"] == "free" and apple.users[UID].app_metadata["tier"] == "free"


def test_sandbox_grants_premium_only_to_listed_accounts(apple, monkeypatch):
    monkeypatch.setattr(settings, "APPLE_IAP_SANDBOX_USER_IDS", f" {OTHER} , {UID.upper()} ")
    r = apple.post("/v1/billing/apple/transactions", json={"signed_transactions": [CA.sign(_txn(environment="Sandbox"))]})
    assert r.status_code == 200 and r.json()["tier"] == "premium"
    meta = apple.users[UID].app_metadata
    assert meta["tier"] == "premium" and meta["premium_source"] == "apple"
    # Taken off the list: the next sync drops the billing Premium.
    monkeypatch.setattr(settings, "APPLE_IAP_SANDBOX_USER_IDS", OTHER)
    import asyncio

    from app.services import entitlements

    assert asyncio.run(entitlements.sync_user_entitlement(apple.db, UID)) == "free"


def test_entitlement_rules_by_environment(monkeypatch):
    from app.services import entitlements

    monkeypatch.setattr(settings, "APPLE_IAP_SANDBOX_USER_IDS", "tester")
    base = {"status": "active", "user_id": "someone"}
    assert entitlements.subscription_grants_premium({**base, "provider": "stripe", "environment": None})
    assert entitlements.subscription_grants_premium({**base, "provider": "apple", "environment": "Production"})
    assert not entitlements.subscription_grants_premium({**base, "provider": "apple", "environment": "Sandbox"})
    assert entitlements.subscription_grants_premium({**base, "user_id": "tester", "environment": "Sandbox"})
    assert not entitlements.subscription_grants_premium({**base, "user_id": "tester", "environment": "Sandbox", "status": "expired"})
    # Ownership still follows the status: an active Sandbox row can't be taken by another token.
    assert entitlements.has_paid_status({**base, "environment": "Sandbox"})


def test_unknown_product_and_bad_signature(apple):
    r = apple.post("/v1/billing/apple/transactions", json={"signed_transactions": [CA.sign(_txn(product="com.x.coins"))]})
    assert r.status_code == 200 and r.json()["ignored"] == 1 and r.json()["linked"] == 0
    forged = _CA().sign(_txn())
    assert apple.post("/v1/billing/apple/transactions", json={"signed_transactions": [forged]}).status_code == 400
    assert _subs(apple) == []


# --- router: notifications -----------------------------------------------------------------------

def _notify(c, body):
    return c.post("/v1/billing/apple/notifications", json=body)


def test_notification_lifecycle(apple):
    t0 = NOW
    sub = _notification("SUBSCRIBED", _txn(signed=t0), signed=t0, subtype="INITIAL_BUY", renewal={"autoRenewStatus": 1})
    r = _notify(apple, sub)
    assert r.status_code == 200 and r.json() == {"received": True, "duplicate": False}
    assert apple.users[UID].app_metadata["tier"] == "premium"
    assert _notify(apple, sub).json()["duplicate"] is True  # same notificationUUID

    # Auto-renew turned off: still premium until the period ends.
    off = _notification("DID_CHANGE_RENEWAL_STATUS", _txn(signed=t0), signed=t0 + timedelta(minutes=1),
                        renewal={"autoRenewStatus": 0})
    assert _notify(apple, off).status_code == 200
    (row,) = _subs(apple)
    assert row["cancel_at_period_end"] is True and row["status"] == "active"

    # Expired (newer) then a stale renewal delivered late (older signedDate): stays expired.
    exp = _notification("EXPIRED", _txn(signed=t0), status=2, signed=t0 + timedelta(minutes=3), subtype="VOLUNTARY")
    assert _notify(apple, exp).status_code == 200
    assert _subs(apple)[0]["status"] == "expired"
    assert apple.users[UID].app_metadata["tier"] == "free"
    late = _notification("DID_RENEW", _txn(signed=t0), status=1, signed=t0 + timedelta(minutes=2))
    assert _notify(apple, late).status_code == 200
    assert _subs(apple)[0]["status"] == "expired"
    assert apple.users[UID].app_metadata["tier"] == "free"


def test_refund_revokes(apple):
    _notify(apple, _notification("SUBSCRIBED", _txn()))
    refund = _notification("REFUND", _txn(revocationDate=_ms(NOW), revocationReason=0), status=5,
                           signed=NOW + timedelta(minutes=1))
    assert _notify(apple, refund).status_code == 200
    assert _subs(apple)[0]["status"] == "revoked"
    assert apple.users[UID].app_metadata["tier"] == "free"


def test_notification_without_token_or_link_is_acknowledged(apple):
    r = _notify(apple, _notification("SUBSCRIBED", _txn(token=None)))
    assert r.status_code == 200 and _subs(apple) == []


def test_notification_checks(apple):
    # Apple-signed but for another app (bundle id, appAppleId): acknowledged so Apple
    # doesn't retry, and nothing stored.
    assert _notify(apple, _notification("SUBSCRIBED", _txn(), bundleId="com.other")).status_code == 200
    assert _notify(apple, _notification("SUBSCRIBED", _txn(), appAppleId=1)).status_code == 200
    # Forged signature, malformed body.
    forged = {"signedPayload": _CA().sign({"notificationType": "TEST", "notificationUUID": "x", "data": {}})}
    assert _notify(apple, forged).status_code == 400
    assert apple.post("/v1/billing/apple/notifications", content=b"nope").status_code == 400
    assert _subs(apple) == []
    # TEST notifications are acknowledged.
    test = {"signedPayload": CA.sign({"notificationType": "TEST", "notificationUUID": str(uuid.uuid4()),
                                       "data": {"bundleId": BUNDLE, "environment": "Sandbox"}, "signedDate": _ms(NOW)})}
    assert _notify(apple, test).json() == {"received": True, "duplicate": False}


def test_notification_failure_releases_claim_for_retry(apple, monkeypatch):
    body = _notification("SUBSCRIBED", _txn())
    real = apple_iap.entitlements.sync_user_entitlement

    async def boom(*_a, **_k):
        raise RuntimeError("gotrue down")

    monkeypatch.setattr(apple_iap.entitlements, "sync_user_entitlement", boom)
    assert _notify(apple, body).status_code == 500
    assert not [r for r in apple.db.rows.get("billing_events", []) if r["event_id"].startswith("apple:")]
    monkeypatch.setattr(apple_iap.entitlements, "sync_user_entitlement", real)
    assert _notify(apple, body).json()["duplicate"] is False
    assert apple.users[UID].app_metadata["tier"] == "premium"


# --- expiry sweep --------------------------------------------------------------------------------

def test_expire_stale(apple, monkeypatch):
    old = _txn(expires=NOW - timedelta(days=5), signed=NOW - timedelta(days=30))
    _notify(apple, _notification("SUBSCRIBED", old, status=1, signed=NOW - timedelta(days=30)))
    assert apple.users[UID].app_metadata["tier"] == "premium"
    monkeypatch.setattr(settings, "APPLE_IAP_EXPIRY_GRACE_HOURS", 48)
    assert asyncio.run(apple_iap.expire_stale(apple.db)) == 1
    assert _subs(apple)[0]["status"] == "expired"
    assert apple.users[UID].app_metadata["tier"] == "free"
    # A renewal signed later still wins over the sweep.
    renewed = _notification("DID_RENEW", _txn(signed=NOW), status=1, signed=NOW)
    assert _notify(apple, renewed).status_code == 200
    assert _subs(apple)[0]["status"] == "active"
    assert apple.users[UID].app_metadata["tier"] == "premium"


def test_purchase_consent_recorded_even_when_notification_came_first(apple):
    # Apple's SUBSCRIBED notification often lands before the app posts the purchase.
    assert _notify(apple, _notification("SUBSCRIBED", _txn(), signed=NOW + timedelta(seconds=10))).status_code == 200
    assert _subs(apple)[0].get("consent_at") is None
    r = apple.post(
        "/v1/billing/apple/transactions",
        json={"signed_transactions": [CA.sign(_txn())], "consent": True, "terms_version": "2026-12"},
    )
    assert r.status_code == 200
    row = _subs(apple)[0]
    assert row["consent_terms_version"] == "2026-12" and row["consent_at"]
    # A restore (no consent) leaves it alone.
    apple.post("/v1/billing/apple/transactions", json={"signed_transactions": [CA.sign(_txn(signed=NOW + timedelta(minutes=1)))]})
    assert _subs(apple)[0]["consent_terms_version"] == "2026-12"


def test_resubscribe_for_another_account_after_lapse_moves_the_row(apple):
    # Account A's subscription expired; the same Apple ID buys again for account OTHER.
    # Apple keeps the originalTransactionId.
    _notify(apple, _notification("EXPIRED", _txn(expires=NOW - timedelta(days=2)), status=2, signed=NOW - timedelta(days=2)))
    assert _subs(apple)[0]["user_id"] == UID
    app.dependency_overrides[account_router.get_current_auth_user] = lambda: apple.users[OTHER]
    r = apple.post("/v1/billing/apple/transactions", json={"signed_transactions": [CA.sign(_txn(token=OTHER))]})
    assert r.status_code == 200 and r.json()["linked"] == 1
    (row,) = _subs(apple)
    assert row["user_id"] == OTHER and row["athlete_id"] == "ath-2" and row["status"] == "active"
    assert apple.users[OTHER].app_metadata["tier"] == "premium"
    assert apple.users[UID].app_metadata["tier"] == "free"


def test_active_row_never_moves(apple):
    _notify(apple, _notification("SUBSCRIBED", _txn()))
    late = _notification("DID_RENEW", _txn(token=OTHER, signed=NOW + timedelta(minutes=1)), signed=NOW + timedelta(minutes=1))
    assert _notify(apple, late).status_code == 200
    assert _subs(apple)[0]["user_id"] == UID


def test_free_trial_keeps_the_regular_price(apple):
    trial = _txn(offerType=1, offerDiscountType="FREE_TRIAL", price=0)
    body = _notification("SUBSCRIBED", trial, renewal={"autoRenewStatus": 1, "renewalPrice": 9990, "currency": "USD"})
    assert _notify(apple, body).status_code == 200
    row = _subs(apple)[0]
    assert row["status"] == "trialing" and row["amount_cents"] == 999
    # Without renewal info the $0 trial price isn't stored either.
    apple.post("/v1/billing/apple/transactions", json={"signed_transactions": [CA.sign(_txn("2000000000000009", offerType=1, offerDiscountType="FREE_TRIAL", price=0))]})
    other = [r for r in _subs(apple) if r["provider_subscription_id"] == "2000000000000009"][0]
    assert other.get("amount_cents") is None


def test_insert_race_rechecks_owner(apple, monkeypatch):
    """Another account inserts the row between our read and our insert: re-read, 409."""
    real_table = apple.db.table
    state = {"raced": False}

    def table(name):
        q = real_table(name)
        if name == "subscriptions" and not state["raced"]:
            orig_insert = q.insert

            def insert(payload):
                state["raced"] = True
                apple.db.rows.setdefault("subscriptions", []).append({**payload, "user_id": OTHER, "synced_at": payload["synced_at"]})
                return orig_insert(payload)

            q.insert = insert
        return q

    monkeypatch.setattr(apple.db, "table", table)
    r = apple.post("/v1/billing/apple/transactions", json={"signed_transactions": [CA.sign(_txn(token=None, signed=NOW + timedelta(seconds=5)))]})
    assert r.status_code == 409
    assert _subs(apple)[0]["user_id"] == OTHER


# --- founding-member product -----------------------------------------------------------------------

FOUNDING = "com.astraphe.premium.founding"


@pytest.fixture
def apple_founding(apple, monkeypatch):
    monkeypatch.setattr(settings, "APPLE_IAP_PRODUCT_FOUNDING", FOUNDING)
    monkeypatch.setattr(settings, "FOUNDING_MEMBER_LIMIT", 2)
    return apple


def test_status_offers_founding_product_while_spots_left(apple_founding):
    r = apple_founding.get("/v1/billing/apple/status").json()
    assert {p["product_id"]: p["plan"] for p in r["products"]} == {MONTHLY: "monthly", ANNUAL: "annual", FOUNDING: "founding"}
    assert r["founding"] == {"limit": 2, "spots_left": 2}


def test_founding_purchase_is_stored_and_takes_a_spot_for_good(apple_founding):
    txn = _txn("2000000000000077", product=FOUNDING, price=59990)
    r = apple_founding.post("/v1/billing/apple/transactions", json={"signed_transactions": [CA.sign(txn)]})
    assert r.status_code == 200 and r.json()["tier"] == "premium"
    (row,) = _subs(apple_founding)
    assert row["plan"] == "founding" and row["billing_interval"] == "year" and row["amount_cents"] == 5999
    assert row["founding_paid_at"]
    # This account can't buy it again; one spot is left for others.
    r = apple_founding.get("/v1/billing/apple/status").json()
    assert FOUNDING not in {p["product_id"] for p in r["products"]} and r["founding"] is None
    from app.services import founding

    assert founding.availability_sync(apple_founding.db, OTHER)["spots_left"] == 1
    # Expired: still counted.
    row["status"] = "expired"
    assert founding.availability_sync(apple_founding.db, OTHER)["spots_left"] == 1


def test_founding_product_hidden_when_sold_out_but_purchase_still_honored(apple_founding):
    apple_founding.db.rows["subscriptions"] = [
        {"user_id": f"x{i}", "provider": "stripe", "provider_subscription_id": f"sub_{i}", "plan": "founding",
         "status": "canceled", "founding_paid_at": NOW.isoformat()}
        for i in range(2)
    ]
    r = apple_founding.get("/v1/billing/apple/status").json()
    assert FOUNDING not in {p["product_id"] for p in r["products"]} and r["founding"] is None
    # Apple already charged: the purchase still unlocks Premium.
    txn = _txn("2000000000000078", product=FOUNDING, price=59990)
    r = apple_founding.post("/v1/billing/apple/transactions", json={"signed_transactions": [CA.sign(txn)]})
    assert r.status_code == 200 and r.json()["tier"] == "premium"


def test_sandbox_founding_purchase_never_takes_a_spot(apple_founding, monkeypatch):
    from app.services import founding

    # Even an allow-listed tester (Premium) doesn't use up a founding spot.
    monkeypatch.setattr(settings, "APPLE_IAP_SANDBOX_USER_IDS", UID)
    txn = _txn("2000000000000079", product=FOUNDING, price=59990, environment="Sandbox")
    r = apple_founding.post("/v1/billing/apple/transactions", json={"signed_transactions": [CA.sign(txn)]})
    assert r.status_code == 200 and r.json()["tier"] == "premium"
    (row,) = _subs(apple_founding)
    assert row["plan"] == "founding" and not row.get("founding_paid_at")
    assert founding.availability_sync(apple_founding.db, OTHER)["spots_left"] == 2
    # The tester's sandbox purchase doesn't stop a real founding purchase later.
    assert founding.availability_sync(apple_founding.db, UID)["eligible"] is True
    # A Sandbox row that was marked paid before this fix doesn't count either.
    row["founding_paid_at"] = NOW.isoformat()
    assert founding.availability_sync(apple_founding.db, OTHER)["spots_left"] == 2
