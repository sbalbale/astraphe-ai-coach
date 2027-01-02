"""Web subscriptions (Stripe): signature check, entitlements, the billing router end to end
(checkout, portal, signed webhooks with dedupe), reminders, price-change notices, account
deletion. Stripe is faked at stripe_client.request; email at stripe_billing.send_email."""
from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.testclient import TestClient

from app.config import settings
from app.dependencies import get_admin_db, get_current_athlete
from app.main import app
from app.routers import account as account_router
from app.routers import admin as admin_router
from app.services import entitlements
from app.services import stripe_billing as sb
from app.services import stripe_client as sc

WHSEC = "whsec_test_secret"
NOW = datetime.now(timezone.utc)


# --- fakes -------------------------------------------------------------------------------------

class _Q:
    def __init__(self, db, table):
        self.db, self.table, self.filters = db, table, []
        self.op, self.payload, self._limit, self._range = "select", None, None, None

    def select(self, *_a, **_k):
        return self

    def insert(self, payload):
        self.op, self.payload = "insert", payload
        return self

    def update(self, payload):
        self.op, self.payload = "update", payload
        return self

    def upsert(self, payload, on_conflict=""):
        self.op, self.payload, self.conflict = "upsert", payload, on_conflict.split(",")
        return self

    def delete(self):
        self.op = "delete"
        return self

    def eq(self, c, v):
        self.filters.append(lambda r: r.get(c) == v)
        return self

    def in_(self, c, vs):
        self.filters.append(lambda r: r.get(c) in vs)
        return self

    def gte(self, c, v):
        self.filters.append(lambda r: r.get(c) is not None and _d(r[c]) >= _d(v))
        return self

    def lt(self, c, v):
        self.filters.append(lambda r: r.get(c) is None or _d(r[c]) < _d(v))
        return self

    def is_(self, c, v):
        assert v == "null"
        self.filters.append(lambda r: r.get(c) is None)
        return self

    def lte(self, c, v):
        self.filters.append(lambda r: r.get(c) is not None and _d(r[c]) <= _d(v))
        return self

    def limit(self, n):
        self._limit = n
        return self

    def range(self, a, b):
        self._range = (a, b)
        return self

    def execute(self):
        rows = self.db.rows.setdefault(self.table, [])
        if self.op == "insert":
            if self.table == "billing_events" and any(r["event_id"] == self.payload["event_id"] for r in rows):
                raise RuntimeError('duplicate key value violates unique constraint "billing_events_pkey"')
            if self.table == "subscriptions" and any(
                r["provider_subscription_id"] == self.payload["provider_subscription_id"] for r in rows
            ):
                raise RuntimeError("23505 duplicate key value")
            rows.append(dict(self.payload))
            return SimpleNamespace(data=[dict(self.payload)])
        if self.op == "upsert":
            for r in rows:
                if all(r.get(k) == self.payload.get(k) for k in self.conflict):
                    r.update(self.payload)
                    return SimpleNamespace(data=[dict(r)])
            rows.append({"created_at": NOW.isoformat(), **self.payload})
            return SimpleNamespace(data=[dict(self.payload)])
        hits = [r for r in rows if all(f(r) for f in self.filters)]
        if self.op == "update":
            for r in hits:
                r.update(self.payload)
        elif self.op == "delete":
            self.db.rows[self.table] = [r for r in rows if r not in hits]
        if self._range:
            hits = hits[self._range[0] : self._range[1] + 1]
        if self._limit is not None:
            hits = hits[: self._limit]
        return SimpleNamespace(data=[dict(r) for r in hits])


def _d(v):
    return sb._dt(v)


def _user(uid="u1", meta=None, email="jo@example.com"):
    return SimpleNamespace(id=uid, app_metadata=dict(meta or {}), created_at="2026-01-01T00:00:00Z", email=email)


class _Db:
    def __init__(self, users):
        self.rows = {"athletes": [{"id": "ath-1", "user_id": "u1", "tier": "free"}]}
        self.users = users
        self.auth = MagicMock()

        def update_user_by_id(uid, attrs):
            u = self.users[uid]
            u.app_metadata = {**u.app_metadata, **attrs.get("app_metadata", {})}
            return SimpleNamespace(user=u)

        self.auth.admin.update_user_by_id.side_effect = update_user_by_id
        self.auth.admin.get_user_by_id.side_effect = lambda uid: SimpleNamespace(user=self.users[uid])

    def table(self, name):
        return _Q(self, name)


class _Stripe:
    """Routes stripe_client.request calls; records them."""

    def __init__(self):
        self.calls: list[tuple[str, str, dict]] = []
        self.subs: dict[str, dict] = {}
        self.invoices: dict[str, dict] = {}
        self.invoice_payments: dict[str, str] = {}  # payment intent -> invoice id
        self.charges: dict[str, dict] = {}
        self.fail_subscription_writes = False

    async def __call__(self, method, path, params=None, *, idempotency_key=None):
        self.calls.append((method, path, params or {}))
        if path.startswith("/prices/"):
            pid = path.split("/")[-1]
            interval = "year" if pid in ("price_annual", "price_founding") else "month"
            amount = {"price_annual": 7999, "price_founding": 5999}.get(pid, 999)
            return {"id": pid, "unit_amount": amount, "currency": "usd",
                    "recurring": {"interval": interval, "interval_count": 1}}
        if path == "/checkout/sessions":
            return {"id": "cs_1", "url": "https://checkout.stripe.com/c/pay/cs_1"}
        if path == "/billing_portal/sessions":
            return {"id": "bps_1", "url": "https://billing.stripe.com/p/session/1"}
        if path == "/subscriptions":
            return {"data": [s for s in self.subs.values() if s["customer"] == params["customer"]]}
        if path.startswith("/subscriptions/"):
            sid = path.split("/")[-1]
            if self.fail_subscription_writes and method != "GET":
                raise sc.StripeError("Stripe unreachable", 0)
            if method == "DELETE":
                self.subs[sid]["status"] = "canceled"
            elif method == "POST":
                self.subs[sid].update(params or {})
            return self.subs[sid]
        if path.startswith("/invoices/"):
            return self.invoices[path.split("/")[-1]]
        if path == "/refunds":
            return {"id": "re_1"}
        if path == "/invoice_payments":
            assert method == "GET" and params["payment"]["type"] == "payment_intent"
            inv = self.invoice_payments.get(params["payment"]["payment_intent"])
            return {"data": [{"id": "inpay_1", "invoice": inv, "status": "paid"}] if inv else []}
        if path.startswith("/charges/"):
            return self.charges[path.split("/")[-1]]
        raise AssertionError(f"unexpected Stripe call {method} {path}")


def _sub(sid="sub_1", status="active", interval="month", user_id="u1", **kw):
    return {
        "id": sid,
        "customer": "cus_1",
        "status": status,
        "cancel_at_period_end": False,
        "current_period_end": int((NOW + timedelta(days=30)).timestamp()),
        "start_date": int(NOW.timestamp()),
        "trial_end": None,
        "latest_invoice": "in_1",
        "metadata": {"user_id": user_id, "consent_at": "2026-12-31T00:00:00Z", "terms_version": "2026-12"},
        "items": {"data": [{"price": {"id": f"price_{'annual' if interval == 'year' else 'monthly'}",
                                      "unit_amount": 7999 if interval == "year" else 999, "currency": "usd",
                                      "recurring": {"interval": interval}}}]},
        **kw,
    }


@pytest.fixture
def billing(monkeypatch):
    monkeypatch.setattr(settings, "STRIPE_SECRET_KEY", "rk_live_x")
    monkeypatch.setattr(settings, "STRIPE_WEBHOOK_SECRET", WHSEC)
    monkeypatch.setattr(settings, "STRIPE_PRICE_MONTHLY", "price_monthly")
    monkeypatch.setattr(settings, "STRIPE_PRICE_ANNUAL", "price_annual")
    monkeypatch.setattr(settings, "STRIPE_TRIAL_DAYS", 0)
    sb.clear_price_cache()
    stripe = _Stripe()
    monkeypatch.setattr(sc, "request", stripe)
    mail = AsyncMock(return_value=True)
    monkeypatch.setattr(sb, "send_email", mail)
    users = {"u1": _user(meta={"tier": "free", "trial_used": True, "trial_ends_at": "2026-01-15T00:00:00Z"})}
    db = _Db(users)
    app.dependency_overrides[account_router.get_current_auth_user] = lambda: users["u1"]
    app.dependency_overrides[get_current_athlete] = lambda: "ath-1"
    app.dependency_overrides[get_admin_db] = lambda: db
    with TestClient(app) as c:
        c.db, c.stripe, c.mail, c.users = db, stripe, mail, users
        yield c
    app.dependency_overrides = {}
    sb.clear_price_cache()


def _post_event(client, event, secret=WHSEC, ts=None):
    body = json.dumps(event).encode()
    return client.post(
        "/v1/billing/stripe/webhook",
        content=body,
        headers={"Stripe-Signature": sc.sign_payload(body, secret, ts), "Content-Type": "application/json"},
    )


def _event(eid, etype, obj):
    return {"id": eid, "type": etype, "livemode": True, "data": {"object": obj}}


def _checkout_done(country="US", sid="sub_1"):
    return _event("evt_cs", "checkout.session.completed", {
        "id": "cs_1", "mode": "subscription", "client_reference_id": "u1", "subscription": sid,
        "customer_details": {"address": {"country": country}},
    })


# --- stripe_client -----------------------------------------------------------------------------

def test_encode_form_brackets():
    out = sc.encode_form({"a": {"b": 1, "c": None}, "l": [{"x": True}], "s": "v"})
    assert out == [("a[b]", "1"), ("l[0][x]", "true"), ("s", "v")]


def test_verify_webhook():
    body = b'{"id":"evt_1","type":"invoice.paid"}'
    assert sc.verify_webhook(body, sc.sign_payload(body, WHSEC), WHSEC)["id"] == "evt_1"
    with pytest.raises(ValueError):
        sc.verify_webhook(body, sc.sign_payload(body, "whsec_other"), WHSEC)
    with pytest.raises(ValueError):
        sc.verify_webhook(body, sc.sign_payload(body, WHSEC, int(time.time()) - 3600), WHSEC)
    with pytest.raises(ValueError):
        sc.verify_webhook(body, None, WHSEC)
    with pytest.raises(ValueError):
        sc.verify_webhook(body + b" ", sc.sign_payload(body, WHSEC), WHSEC)


def test_billing_disabled_without_config(monkeypatch):
    for k in ("STRIPE_SECRET_KEY", "STRIPE_WEBHOOK_SECRET", "STRIPE_PRICE_MONTHLY", "STRIPE_PRICE_ANNUAL"):
        monkeypatch.setattr(settings, k, None)
    assert not sc.billing_enabled()


# --- entitlements ------------------------------------------------------------------------------

def test_paying_subscription_grants_premium():
    assert entitlements.decide_tier_update({"tier": "free"}, [{"status": "active", "provider": "stripe"}]) == {
        "tier": "premium", "premium_source": "stripe"}
    assert entitlements.decide_tier_update({"tier": "trial"}, [{"status": "past_due", "provider": "apple"}]) == {
        "tier": "premium", "premium_source": "apple"}


def test_admin_premium_is_never_taken_away():
    assert entitlements.decide_tier_update({"tier": "premium"}, []) is None
    assert entitlements.decide_tier_update({"tier": "premium"}, [{"status": "canceled", "provider": "stripe"}]) is None


def test_billing_premium_ends_back_to_trial_or_free():
    future = (NOW + timedelta(days=3)).isoformat()
    meta = {"tier": "premium", "premium_source": "stripe", "trial_ends_at": future}
    assert entitlements.decide_tier_update(meta, [{"status": "canceled"}]) == {"tier": "trial", "premium_source": None}
    meta["trial_ends_at"] = "2026-01-01T00:00:00Z"
    assert entitlements.decide_tier_update(meta, [{"status": "unpaid"}]) == {"tier": "free", "premium_source": None}


def test_no_change_for_free_without_subscription():
    assert entitlements.decide_tier_update({"tier": "free"}, []) is None
    assert entitlements.decide_tier_update({"tier": "trial"}, [{"status": "incomplete"}]) is None


# --- router: disabled ----------------------------------------------------------------------------

def test_disabled_status_and_routes(monkeypatch):
    for k in ("STRIPE_SECRET_KEY", "STRIPE_WEBHOOK_SECRET", "STRIPE_PRICE_MONTHLY", "STRIPE_PRICE_ANNUAL"):
        monkeypatch.setattr(settings, k, None)
    app.dependency_overrides[account_router.get_current_auth_user] = lambda: _user()
    app.dependency_overrides[get_current_athlete] = lambda: "ath-1"
    app.dependency_overrides[get_admin_db] = lambda: MagicMock()
    try:
        with TestClient(app) as c:
            assert c.get("/v1/billing/status").json() == {"status": "success", "enabled": False}
            assert c.post("/v1/billing/checkout", json={"plan": "monthly", "consent": True}).status_code == 404
            assert c.post("/v1/billing/portal").status_code == 404
            assert c.post("/v1/billing/stripe/webhook", content=b"{}").status_code == 404
    finally:
        app.dependency_overrides = {}


# --- router: checkout and portal ---------------------------------------------------------------

def test_status_lists_live_prices(billing):
    r = billing.get("/v1/billing/status").json()
    assert r["enabled"] is True
    assert {p["plan"]: p["amount_cents"] for p in r["plans"]} == {"monthly": 999, "annual": 7999}
    assert r["subscription"] is None and r["trial_days"] == 0
    assert r["terms_version"] == settings.BILLING_TERMS_VERSION
    assert r["terms_url"].endswith("/subscription-terms")


def test_checkout_requires_consent_and_current_terms(billing):
    r = billing.post("/v1/billing/checkout", json={"plan": "monthly", "consent": False, "terms_version": "2026-12"})
    assert r.status_code == 400
    r = billing.post("/v1/billing/checkout", json={"plan": "monthly", "consent": True, "payer_ack": True, "terms_version": "old"})
    assert r.status_code == 409
    assert not [c for c in billing.stripe.calls if c[1] == "/checkout/sessions"]


def test_checkout_session_params(billing):
    r = billing.post("/v1/billing/checkout", json={"plan": "annual", "consent": True, "payer_ack": True, "terms_version": "2026-12"})
    assert r.status_code == 200
    assert r.json()["url"].startswith("https://checkout.stripe.com/")
    params = next(c[2] for c in billing.stripe.calls if c[1] == "/checkout/sessions")
    assert params["mode"] == "subscription"
    assert params["line_items"] == [{"price": "price_annual", "quantity": 1}]
    assert params["automatic_tax"] == {"enabled": True}
    assert params["billing_address_collection"] == "required"
    assert params["customer_email"] == "jo@example.com"
    assert params["subscription_data"]["metadata"]["user_id"] == "u1"
    assert params["subscription_data"]["metadata"]["consent_at"]
    assert params["subscription_data"]["trial_period_days"] is None  # trial already used
    assert "Renews automatically every year at $79.99" in params["custom_text"]["submit"]["message"]


def test_checkout_offers_card_trial_only_to_never_trialed(billing, monkeypatch):
    monkeypatch.setattr(settings, "STRIPE_TRIAL_DAYS", 8)
    billing.users["u1"].app_metadata = {"tier": "free"}
    billing.post("/v1/billing/checkout", json={"plan": "monthly", "consent": True, "payer_ack": True, "terms_version": "2026-12"})
    params = next(c[2] for c in billing.stripe.calls if c[1] == "/checkout/sessions")
    assert params["subscription_data"]["trial_period_days"] == 8
    monkeypatch.setattr(settings, "STRIPE_TRIAL_DAYS", 7)  # reminder would land on day 0: refused
    assert sb.configured_trial_days() == 0


def test_checkout_refused_with_existing_subscription_or_admin_premium(billing):
    billing.db.rows["subscriptions"] = [{"user_id": "u1", "provider": "stripe", "status": "active",
                                         "provider_subscription_id": "sub_0", "provider_customer_id": "cus_1"}]
    body = {"plan": "monthly", "consent": True, "payer_ack": True, "terms_version": "2026-12"}
    assert billing.post("/v1/billing/checkout", json=body).status_code == 409
    billing.db.rows["subscriptions"] = []
    billing.users["u1"].app_metadata = {"tier": "premium"}
    assert billing.post("/v1/billing/checkout", json=body).status_code == 409


def test_portal(billing):
    assert billing.post("/v1/billing/portal").status_code == 404
    billing.db.rows["subscriptions"] = [{"user_id": "u1", "provider": "stripe", "status": "active",
                                         "provider_subscription_id": "sub_0", "provider_customer_id": "cus_9"}]
    r = billing.post("/v1/billing/portal")
    assert r.status_code == 200 and r.json()["url"].startswith("https://billing.stripe.com/")
    assert billing.stripe.calls[-1][2]["customer"] == "cus_9"


# --- router: webhooks ----------------------------------------------------------------------------

def test_webhook_rejects_bad_signature(billing):
    assert _post_event(billing, _checkout_done(), secret="whsec_wrong").status_code == 400
    assert billing.users["u1"].app_metadata["tier"] == "free"


def test_checkout_completed_grants_premium_and_acknowledges_once(billing):
    billing.stripe.subs["sub_1"] = _sub()
    r = _post_event(billing, _checkout_done())
    assert r.status_code == 200 and r.json() == {"received": True, "duplicate": False}
    meta = billing.users["u1"].app_metadata
    assert meta["tier"] == "premium" and meta["premium_source"] == "stripe"
    assert billing.db.rows["athletes"][0]["tier"] == "premium"
    row = billing.db.rows["subscriptions"][0]
    assert row["status"] == "active" and row["billing_interval"] == "month" and row["consent_at"]
    assert billing.mail.await_count == 1
    to, subject, text, _html = billing.mail.await_args.args
    assert to == "jo@example.com" and "Premium Monthly" in subject
    assert "$9.99 per month" in text and "renews automatically" in text and "Cancel plan" in text
    # Same event again: deduplicated, nothing re-sent.
    r = _post_event(billing, _checkout_done())
    assert r.json()["duplicate"] is True and billing.mail.await_count == 1


def test_non_us_checkout_is_cancelled_and_refunded(billing):
    billing.stripe.subs["sub_1"] = _sub()
    billing.stripe.invoices["in_1"] = {"id": "in_1", "payment_intent": "pi_1", "amount_paid": 999}
    assert _post_event(billing, _checkout_done(country="CA")).status_code == 200
    assert ("DELETE", "/subscriptions/sub_1", {}) in billing.stripe.calls
    assert any(c[1] == "/refunds" and c[2] == {"payment_intent": "pi_1"} for c in billing.stripe.calls)
    assert billing.users["u1"].app_metadata["tier"] == "free"
    assert "only to residents of the United States" in billing.mail.await_args.args[2]


def test_subscription_deleted_downgrades_billing_premium(billing):
    billing.stripe.subs["sub_1"] = _sub()
    _post_event(billing, _checkout_done())
    billing.stripe.subs["sub_1"] = _sub(status="canceled")
    r = _post_event(billing, _event("evt_del", "customer.subscription.deleted", {"id": "sub_1"}))
    assert r.status_code == 200
    assert billing.users["u1"].app_metadata["tier"] == "free"
    assert billing.db.rows["athletes"][0]["tier"] == "free"


def test_subscription_deleted_keeps_admin_premium(billing):
    billing.users["u1"].app_metadata = {"tier": "premium"}
    billing.stripe.subs["sub_1"] = _sub(status="canceled")
    _post_event(billing, _event("evt_del", "customer.subscription.deleted", {"id": "sub_1"}))
    assert billing.users["u1"].app_metadata["tier"] == "premium"


def test_cancel_at_period_end_sends_confirmation(billing):
    billing.stripe.subs["sub_1"] = _sub()
    _post_event(billing, _checkout_done())
    billing.stripe.subs["sub_1"] = _sub(cancel_at_period_end=True)
    _post_event(billing, _event("evt_upd", "customer.subscription.updated", {"id": "sub_1"}))
    assert "is cancelled" in billing.mail.await_args.args[1]
    assert billing.users["u1"].app_metadata["tier"] == "premium"  # until the period ends


def test_trial_will_end_reminder_once(billing):
    trial_end = int((NOW + timedelta(days=3)).timestamp())
    billing.stripe.subs["sub_1"] = _sub(status="trialing", trial_end=trial_end)
    _post_event(billing, _event("evt_t1", "customer.subscription.trial_will_end", {"id": "sub_1"}))
    _post_event(billing, _event("evt_t2", "customer.subscription.trial_will_end", {"id": "sub_1"}))
    assert billing.mail.await_count == 1
    assert "free trial is ending" in billing.mail.await_args.args[1]


def test_invoice_paid_receipt_and_payment_failed(billing):
    billing.stripe.subs["sub_1"] = _sub()
    inv = {"id": "in_2", "subscription": "sub_1", "billing_reason": "subscription_cycle", "amount_paid": 1062,
           "amount_due": 1062, "currency": "usd", "lines": {"data": []}}
    _post_event(billing, _event("evt_p", "invoice.paid", inv))
    assert "receipt" in billing.mail.await_args.args[1] and "$10.62" in billing.mail.await_args.args[2]
    billing.stripe.subs["sub_1"] = _sub(status="past_due")
    _post_event(billing, _event("evt_f", "invoice.payment_failed", {**inv, "id": "in_3"}))
    assert "didn't go through" in billing.mail.await_args.args[1]
    assert billing.users["u1"].app_metadata["tier"] == "premium"  # past_due keeps access during retries
    first = {**inv, "id": "in_4", "billing_reason": "subscription_create"}
    n = billing.mail.await_count
    _post_event(billing, _event("evt_c", "invoice.paid", first))
    assert billing.mail.await_count == n  # the acknowledgment covers the first charge


def test_failed_processing_is_retried(billing, monkeypatch):
    billing.stripe.subs["sub_1"] = _sub()
    real = entitlements.sync_user_entitlement
    calls = {"n": 0}

    async def flaky(db, uid):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("gotrue down")
        return await real(db, uid)

    monkeypatch.setattr(entitlements, "sync_user_entitlement", flaky)
    assert _post_event(billing, _checkout_done()).status_code == 500
    assert not [r for r in billing.db.rows.get("billing_events", []) if r["event_id"] == "evt:evt_cs"]
    # Stripe's retry runs it again.
    assert _post_event(billing, _checkout_done()).json()["duplicate"] is False
    assert billing.users["u1"].app_metadata["tier"] == "premium"


def test_unhandled_event_is_acknowledged(billing):
    assert _post_event(billing, _event("evt_x", "customer.created", {"id": "cus_1"})).status_code == 200


# --- reminders -------------------------------------------------------------------------------------

def _row(**kw):
    base = {"user_id": "u1", "provider": "stripe", "provider_subscription_id": "sub_1", "status": "active",
            "billing_interval": "month", "amount_cents": 999, "currency": "usd", "cancel_at_period_end": False,
            "current_period_end": (NOW + timedelta(days=20)).isoformat(), "trial_end": None,
            "started_at": NOW.isoformat()}
    return {**base, **kw}


def test_reminder_sweep(billing):
    billing.db.rows["subscriptions"] = [
        _row(provider_subscription_id="sub_t", status="trialing", trial_end=(NOW + timedelta(days=6)).isoformat()),
        _row(provider_subscription_id="sub_t_late", status="trialing", trial_end=(NOW + timedelta(days=12)).isoformat()),
        _row(provider_subscription_id="sub_a", billing_interval="year", amount_cents=7999),
        _row(provider_subscription_id="sub_a_far", billing_interval="year",
             current_period_end=(NOW + timedelta(days=60)).isoformat()),
        _row(provider_subscription_id="sub_a_cancelled", billing_interval="year", cancel_at_period_end=True),
        _row(provider_subscription_id="sub_m_old", started_at=(NOW - timedelta(days=400)).isoformat()),
        _row(provider_subscription_id="sub_m_new"),
    ]
    sent = asyncio.run(sb.run_reminders(billing.db, NOW))
    assert sent == {"trial": 1, "renewal": 1, "yearly": 1}
    assert asyncio.run(sb.run_reminders(billing.db, NOW)) == {"trial": 0, "renewal": 0, "yearly": 0}
    subjects = [c.args[1] for c in billing.mail.await_args_list]
    assert any("renews soon" in s for s in subjects) and any("trial is ending" in s for s in subjects)


def test_email_failure_is_retried_by_the_next_sweep(billing):
    billing.db.rows["subscriptions"] = [_row(billing_interval="year")]
    billing.mail.return_value = False
    assert asyncio.run(sb.run_reminders(billing.db, NOW))["renewal"] == 0
    billing.mail.return_value = True
    assert asyncio.run(sb.run_reminders(billing.db, NOW))["renewal"] == 1


# --- price change notice (admin) -------------------------------------------------------------------

def test_price_change_notice(billing):
    app.dependency_overrides[admin_router.get_admin_user] = lambda: {"user_id": "admin"}
    billing.db.rows["subscriptions"] = [_row(price_id="price_monthly"), _row(provider_subscription_id="sub_2",
                                                                              price_id="price_monthly", status="canceled")]
    soon = (NOW + timedelta(days=10)).date().isoformat()
    body = {"price_id": "price_monthly", "new_amount_cents": 1299, "effective_date": soon}
    assert billing.post("/v1/billing/admin/price-change-notice", json=body).status_code == 400
    body["effective_date"] = (NOW + timedelta(days=45)).date().isoformat()
    r = billing.post("/v1/billing/admin/price-change-notice", json=body)
    assert r.json()["subscribers"] == 1 and r.json()["sent"] == 1
    text = billing.mail.await_args.args[2]
    assert "from $9.99 to $12.99" in text and "cancel before it takes effect" in text
    assert billing.post("/v1/billing/admin/price-change-notice", json=body).json()["sent"] == 0  # once


def test_price_change_notice_needs_admin(billing):
    body = {"price_id": "p", "new_amount_cents": 1, "effective_date": "2030-01-01"}
    assert billing.post("/v1/billing/admin/price-change-notice", json=body).status_code in (401, 403)


# --- review fixes: duplicates, stale writes, required emails ---------------------------------------

def test_second_checkout_is_cancelled_and_refunded(billing):
    billing.stripe.subs["sub_1"] = _sub()
    _post_event(billing, _checkout_done())
    billing.stripe.subs["sub_2"] = _sub(sid="sub_2", latest_invoice="in_2")
    billing.stripe.invoices["in_2"] = {"id": "in_2", "payment_intent": "pi_2", "amount_paid": 999}
    ev = _checkout_done(sid="sub_2")
    ev["id"] = "evt_cs2"
    assert _post_event(billing, ev).status_code == 200
    assert ("DELETE", "/subscriptions/sub_2", {}) in billing.stripe.calls
    assert any(c[1] == "/refunds" and c[2] == {"payment_intent": "pi_2"} for c in billing.stripe.calls)
    assert "duplicate" in billing.mail.await_args.args[1]
    assert billing.users["u1"].app_metadata["tier"] == "premium"  # the first one still counts


def test_older_read_does_not_overwrite_newer_row(billing):
    billing.stripe.subs["sub_1"] = _sub(status="canceled")
    later = (NOW + timedelta(minutes=5)).isoformat()
    row, _ = sb._store_sync(billing.db, billing.stripe.subs["sub_1"], "u1", later)
    assert row["status"] == "canceled"
    stale = _sub(status="active")
    row, prev = sb._store_sync(billing.db, stale, "u1", NOW.isoformat())
    assert row["status"] == "canceled" and prev["status"] == "canceled"
    assert billing.db.rows["subscriptions"][0]["status"] == "canceled"


def test_webhook_email_failure_makes_stripe_retry(billing):
    billing.stripe.subs["sub_1"] = _sub()
    billing.mail.return_value = False
    settings_mode = settings.EMAIL_DELIVERY
    settings.EMAIL_DELIVERY = "resend"
    try:
        assert _post_event(billing, _checkout_done()).status_code == 500
        billing.mail.return_value = True
        assert _post_event(billing, _checkout_done()).json()["duplicate"] is False
        assert billing.mail.await_count == 2
    finally:
        settings.EMAIL_DELIVERY = settings_mode


def test_webhook_succeeds_when_email_is_off(billing, monkeypatch):
    billing.stripe.subs["sub_1"] = _sub()
    billing.mail.return_value = False
    monkeypatch.setattr(settings, "EMAIL_DELIVERY", "off")
    assert _post_event(billing, _checkout_done()).status_code == 200


# --- account deletion ------------------------------------------------------------------------------

def test_account_deletion_stops_renewals_then_cancels(billing):
    billing.stripe.subs["sub_1"] = _sub()
    billing.stripe.subs["sub_unstored"] = _sub(sid="sub_unstored")  # webhook not stored yet
    billing.db.rows["subscriptions"] = [_row(provider_customer_id="cus_1"),
                                        _row(provider_subscription_id="sub_old", status="canceled")]
    ids = asyncio.run(sb.stop_renewals_for_deletion(billing.db, "u1"))
    assert ids == ["sub_1", "sub_unstored"]
    assert all(billing.stripe.subs[i]["cancel_at_period_end"] is True for i in ids)
    assert asyncio.run(sb.finish_cancellations_after_deletion(ids)) == 2
    assert billing.stripe.subs["sub_1"]["status"] == "canceled"


def test_account_deletion_stops_when_stripe_is_down(billing):
    billing.stripe.subs["sub_1"] = _sub()
    billing.db.rows["subscriptions"] = [_row(provider_customer_id="cus_1")]
    billing.stripe.fail_subscription_writes = True
    with pytest.raises(sb.BillingError) as exc:
        asyncio.run(sb.stop_renewals_for_deletion(billing.db, "u1"))
    assert exc.value.status_code == 503


def test_account_deletion_noop_without_billing(monkeypatch):
    monkeypatch.setattr(settings, "STRIPE_SECRET_KEY", None)
    assert asyncio.run(sb.stop_renewals_for_deletion(MagicMock(), "u1")) == []


# --- pricing: payer acknowledgment, founding-member plan ----------------------------------------

def _checkout(billing, plan="monthly", **kw):
    body = {"plan": plan, "consent": True, "payer_ack": True, "terms_version": "2026-12", **kw}
    return billing.post("/v1/billing/checkout", json=body)


def _founding_sub(sid="sub_f", status="active", user_id="u1"):
    sub = _sub(sid, status=status, interval="year", user_id=user_id)
    sub["items"]["data"][0]["price"].update({"id": "price_founding", "unit_amount": 5999})
    return sub


def _founding_rows(n, **kw):
    return [
        {"user_id": f"other-{i}", "provider": "stripe", "provider_subscription_id": f"sub_x{i}",
         "plan": "founding", "status": "active", "founding_paid_at": NOW.isoformat(), **kw}
        for i in range(n)
    ]


@pytest.fixture
def founding_billing(billing, monkeypatch):
    monkeypatch.setattr(settings, "STRIPE_PRICE_FOUNDING", "price_founding")
    monkeypatch.setattr(settings, "FOUNDING_MEMBER_LIMIT", 3)
    return billing


def test_checkout_requires_payer_acknowledgment(billing):
    r = _checkout(billing, payer_ack=False)
    assert r.status_code == 400 and "who is paying" in r.json()["detail"]
    assert not [c for c in billing.stripe.calls if c[1] == "/checkout/sessions"]


def test_payer_acknowledgment_wording_and_storage_adult(billing):
    r = billing.get("/v1/billing/status").json()
    assert r["payer_ack_role"] == "adult_or_guardian"
    assert r["payer_ack_text"].startswith("I'm 18 or older, or I'm the parent or guardian")
    assert _checkout(billing).status_code == 200
    meta = next(c[2] for c in billing.stripe.calls if c[1] == "/checkout/sessions")["subscription_data"]["metadata"]
    assert meta["payer_ack_role"] == "adult_or_guardian" and meta["payer_ack_at"] == meta["consent_at"]
    # Stored with the subscription, like the renewal consent.
    sub = _sub()
    sub["metadata"].update({"payer_ack_at": meta["payer_ack_at"], "payer_ack_role": meta["payer_ack_role"]})
    row = sb.row_from_subscription(sub, "u1", "ath-1")
    assert row["payer_ack_role"] == "adult_or_guardian" and row["payer_ack_at"] == meta["payer_ack_at"]
    assert row["consent_terms_version"] == "2026-12"


def test_payer_acknowledgment_is_guardian_wording_for_minor(billing):
    dob = NOW.date().replace(year=NOW.year - 15).isoformat()
    billing.db.rows["athletes"][0]["date_of_birth"] = dob
    r = billing.get("/v1/billing/status").json()
    assert r["payer_ack_role"] == "guardian"
    assert r["payer_ack_text"].startswith("I'm the parent or guardian of this account holder")
    assert _checkout(billing).status_code == 200
    meta = next(c[2] for c in billing.stripe.calls if c[1] == "/checkout/sessions")["subscription_data"]["metadata"]
    assert meta["payer_ack_role"] == "guardian"


def test_founding_plan_offered_with_spots_left(founding_billing):
    founding_billing.db.rows["subscriptions"] = _founding_rows(1)
    r = founding_billing.get("/v1/billing/status").json()
    assert {p["plan"]: p["amount_cents"] for p in r["plans"]} == {"monthly": 999, "annual": 7999, "founding": 5999}
    assert r["founding"] == {"limit": 3, "spots_left": 2}


def test_founding_plan_hidden_and_refused_when_sold_out(founding_billing):
    # Lapsed founding members keep their spot; a never-paid checkout doesn't take one.
    founding_billing.db.rows["subscriptions"] = [
        *_founding_rows(2),
        *_founding_rows(1, provider_subscription_id="sub_lapsed", status="canceled"),
        {"user_id": "x", "provider": "stripe", "provider_subscription_id": "sub_inc", "plan": "founding",
         "status": "incomplete_expired", "founding_paid_at": None},
    ]
    r = founding_billing.get("/v1/billing/status").json()
    assert "founding" not in {p["plan"] for p in r["plans"]} and r["founding"] is None
    res = _checkout(founding_billing, "founding")
    assert res.status_code == 409 and "sold out" in res.json()["detail"]
    assert not [c for c in founding_billing.stripe.calls if c[1] == "/checkout/sessions"]


def test_founding_counts_apple_and_unpaid_trials(founding_billing):
    founding_billing.db.rows["subscriptions"] = [
        *_founding_rows(1, provider="apple", provider_subscription_id="2000001"),
        *_founding_rows(1, status="trialing", founding_paid_at=None),  # holds a spot while it lasts
        *_founding_rows(1, provider_subscription_id="sub_trial_gone", status="canceled", founding_paid_at=None),
    ]
    assert founding_billing.get("/v1/billing/status").json()["founding"] == {"limit": 3, "spots_left": 1}


def test_founding_checkout_uses_founding_price(founding_billing):
    assert _checkout(founding_billing, "founding").status_code == 200
    params = next(c[2] for c in founding_billing.stripe.calls if c[1] == "/checkout/sessions")
    assert params["line_items"] == [{"price": "price_founding", "quantity": 1}]
    assert params["subscription_data"]["metadata"]["plan"] == "founding"
    assert "every year at $59.99" in params["custom_text"]["submit"]["message"]


def test_lapsed_founding_member_cannot_rejoin_at_founding_price(founding_billing):
    founding_billing.db.rows["subscriptions"] = [
        {"user_id": "u1", "provider": "stripe", "provider_subscription_id": "sub_old", "plan": "founding",
         "status": "canceled", "founding_paid_at": NOW.isoformat()},
    ]
    r = founding_billing.get("/v1/billing/status").json()
    assert "founding" not in {p["plan"] for p in r["plans"]} and r["founding"] is None
    res = _checkout(founding_billing, "founding")
    assert res.status_code == 409 and "first founding membership" in res.json()["detail"]
    assert _checkout(founding_billing, "annual").status_code == 200


def test_founding_webhook_stores_plan_and_marks_spot_paid(founding_billing):
    founding_billing.stripe.subs["sub_f"] = _founding_sub()
    asyncio.run(sb.sync_subscription(founding_billing.db, "sub_f", "u1"))
    row = next(r for r in founding_billing.db.rows["subscriptions"] if r["provider_subscription_id"] == "sub_f")
    assert row["plan"] == "founding" and row["billing_interval"] == "year" and row["amount_cents"] == 5999
    assert row["founding_paid_at"]
    first = row["founding_paid_at"]
    # Switched to monthly in the Portal, then cancelled: the spot stays used.
    founding_billing.stripe.subs["sub_f"] = _sub("sub_f", status="canceled")
    asyncio.run(sb.sync_subscription(founding_billing.db, "sub_f", "u1"))
    row = next(r for r in founding_billing.db.rows["subscriptions"] if r["provider_subscription_id"] == "sub_f")
    assert row["plan"] == "monthly" and row["founding_paid_at"] == first
    assert founding_billing.get("/v1/billing/status").json()["founding"] is None  # u1 can't rejoin


def test_founding_trial_or_failed_first_charge_does_not_mark_paid(founding_billing):
    for status in ("trialing", "past_due"):
        founding_billing.stripe.subs["sub_f"] = _founding_sub(status=status)
        asyncio.run(sb.sync_subscription(founding_billing.db, "sub_f", "u1"))
        row = next(r for r in founding_billing.db.rows["subscriptions"] if r["provider_subscription_id"] == "sub_f")
        assert row["plan"] == "founding" and not row.get("founding_paid_at")


def test_unpaid_founding_checkout_does_not_block_a_later_one(founding_billing):
    founding_billing.db.rows["subscriptions"] = [
        {"user_id": "u1", "provider": "stripe", "provider_subscription_id": "sub_3ds", "plan": "founding",
         "status": "incomplete_expired", "founding_paid_at": None},
    ]
    assert founding_billing.get("/v1/billing/status").json()["founding"] == {"limit": 3, "spots_left": 3}
    assert _checkout(founding_billing, "founding").status_code == 200


def test_status_falls_back_to_adult_or_guardian_wording_when_dob_read_fails(billing, monkeypatch):
    async def boom(*_a):
        raise RuntimeError("db down")

    monkeypatch.setattr(sb, "payer_role", boom)
    r = billing.get("/v1/billing/status")
    assert r.status_code == 200 and r.json()["payer_ack_role"] == "adult_or_guardian"


def test_founding_acknowledgment_email_names_the_plan(founding_billing):
    from app.services import billing_notices as notices

    _subject, text, _html = notices.acknowledgment(
        amount_cents=5999, currency="usd", interval="year", trial_end=None, next_charge=NOW, plan="founding"
    )
    assert "Founding member" in text and "can't be restarted" in text


# --- Managed Payments (Stripe as merchant of record) and API version basil shapes ---------

def test_checkout_session_params_managed_payments(billing, monkeypatch):
    monkeypatch.setattr(settings, "STRIPE_MANAGED_PAYMENTS", True)
    r = billing.post("/v1/billing/checkout", json={"plan": "annual", "consent": True, "payer_ack": True, "terms_version": "2026-12"})
    assert r.status_code == 200
    params = next(c[2] for c in billing.stripe.calls if c[1] == "/checkout/sessions")
    assert params["managed_payments"] == {"enabled": True}
    # Parameters Stripe controls as merchant of record must not be sent.
    assert "automatic_tax" not in params and "customer_update" not in params
    assert "custom_text" not in params  # Stripe refuses it under Managed Payments
    assert params["billing_address_collection"] == "required"


def test_managed_payments_checkout_with_existing_customer_skips_customer_update(billing, monkeypatch):
    monkeypatch.setattr(settings, "STRIPE_MANAGED_PAYMENTS", True)
    billing.db.rows.setdefault("subscriptions", []).append(
        {"user_id": "u1", "provider": "stripe", "provider_subscription_id": "sub_old", "provider_customer_id": "cus_1",
         "status": "canceled", "plan": "monthly"})
    r = billing.post("/v1/billing/checkout", json={"plan": "monthly", "consent": True, "payer_ack": True, "terms_version": "2026-12"})
    assert r.status_code == 200, r.text
    params = next(c[2] for c in billing.stripe.calls if c[1] == "/checkout/sessions")
    assert params.get("customer") == "cus_1"
    assert "customer_update" not in params


def test_non_us_refund_uses_basil_invoice_payments(billing):
    billing.stripe.subs["sub_1"] = _sub()
    billing.stripe.invoices["in_1"] = {
        "id": "in_1", "amount_paid": 999,
        "payments": {"data": [{"status": "paid", "payment": {"type": "payment_intent", "payment_intent": "pi_9"}}]},
    }
    assert _post_event(billing, _checkout_done(country="CA")).status_code == 200
    get = next(c for c in billing.stripe.calls if c[1] == "/invoices/in_1")
    assert get[2] == {"expand": ["payments"]}
    assert any(c[1] == "/refunds" and c[2] == {"payment_intent": "pi_9"} for c in billing.stripe.calls)


def test_invoice_events_read_basil_parent_subscription(billing):
    billing.stripe.subs["sub_1"] = _sub()
    inv = {"id": "in_7", "parent": {"type": "subscription_details", "subscription_details": {"subscription": "sub_1"}},
           "billing_reason": "subscription_cycle", "amount_paid": 999, "amount_due": 999, "currency": "usd",
           "lines": {"data": []}}
    _post_event(billing, _event("evt_b1", "invoice.paid", inv))
    assert "receipt" in billing.mail.await_args.args[1]


def test_managed_payments_leaves_receipts_to_stripe(billing, monkeypatch):
    monkeypatch.setattr(settings, "STRIPE_MANAGED_PAYMENTS", True)
    billing.stripe.subs["sub_1"] = _sub()
    inv = {"id": "in_8", "parent": {"subscription_details": {"subscription": "sub_1"}},
           "billing_reason": "subscription_cycle", "amount_paid": 999, "amount_due": 999, "currency": "usd",
           "lines": {"data": []}}
    n = billing.mail.await_count
    _post_event(billing, _event("evt_b2", "invoice.paid", inv))
    assert billing.mail.await_count == n
    # A failed payment still gets our notice.
    billing.stripe.subs["sub_1"] = _sub(status="past_due")
    _post_event(billing, _event("evt_b3", "invoice.payment_failed", {**inv, "id": "in_9"}))
    assert "didn't go through" in billing.mail.await_args.args[1]


def test_basil_subscription_period_end_on_items(billing):
    sub = _sub()
    del sub["current_period_end"]
    end = int((NOW + timedelta(days=365)).timestamp())
    sub["items"]["data"][0]["current_period_end"] = end
    row = sb.row_from_subscription(sub, "u1", None)
    assert row["current_period_end"] is not None and row["current_period_end"].startswith(str((NOW + timedelta(days=365)).year))


# --- chargebacks and refunds end Premium at once ---------------------------------------------------

def _paid_sub(billing, sid="sub_1", pi="pi_1", inv="in_1"):
    billing.stripe.subs[sid] = _sub(sid)
    billing.stripe.invoices[inv] = {"id": inv, "parent": {"subscription_details": {"subscription": sid}}}
    billing.stripe.invoice_payments[pi] = inv
    _post_event(billing, _checkout_done(sid=sid))
    assert billing.users["u1"].app_metadata["tier"] == "premium"


def _cancels(billing, sid="sub_1"):
    return [c for c in billing.stripe.calls if c[0] == "DELETE" and c[1] == f"/subscriptions/{sid}"]


def test_dispute_cancels_subscription_at_once_without_refund(billing):
    _paid_sub(billing)
    dispute = {"id": "dp_1", "object": "dispute", "charge": "ch_1", "payment_intent": "pi_1", "amount": 1062}
    assert _post_event(billing, _event("evt_dp", "charge.dispute.created", dispute)).status_code == 200
    assert len(_cancels(billing)) == 1
    assert not [c for c in billing.stripe.calls if c[1] == "/refunds"]  # the dispute already moves the money
    assert ("GET", "/invoice_payments", {"payment": {"type": "payment_intent", "payment_intent": "pi_1"}, "limit": 10}) in billing.stripe.calls
    assert billing.users["u1"].app_metadata["tier"] == "free"
    row = next(r for r in billing.db.rows["subscriptions"] if r["provider_subscription_id"] == "sub_1")
    assert row["status"] == "canceled"
    # A redelivery is deduplicated; a second event for the same charge doesn't cancel twice.
    assert _post_event(billing, _event("evt_dp", "charge.dispute.created", dispute)).json()["duplicate"] is True
    _post_event(billing, _event("evt_dp2", "charge.dispute.created", {**dispute, "id": "dp_2"}))
    assert len(_cancels(billing)) == 1


def test_dispute_without_payment_intent_is_looked_up_through_the_charge(billing):
    _paid_sub(billing)
    billing.stripe.charges["ch_1"] = {"id": "ch_1", "object": "charge", "payment_intent": "pi_1"}
    dispute = {"id": "dp_1", "object": "dispute", "charge": "ch_1", "payment_intent": None}
    _post_event(billing, _event("evt_dp", "charge.dispute.created", dispute))
    assert len(_cancels(billing)) == 1 and billing.users["u1"].app_metadata["tier"] == "free"


def test_dispute_on_a_non_subscription_payment_is_ignored(billing):
    _paid_sub(billing)
    dispute = {"id": "dp_9", "object": "dispute", "charge": "ch_9", "payment_intent": "pi_other"}
    assert _post_event(billing, _event("evt_dp", "charge.dispute.created", dispute)).status_code == 200
    assert not _cancels(billing) and billing.users["u1"].app_metadata["tier"] == "premium"


def test_full_refund_ends_premium_partial_refund_does_not(billing):
    _paid_sub(billing)
    charge = {"id": "ch_1", "object": "charge", "payment_intent": "pi_1", "amount": 1062}
    partial = {**charge, "amount_refunded": 500, "refunded": False}
    _post_event(billing, _event("evt_r1", "charge.refunded", partial))
    assert not _cancels(billing) and billing.users["u1"].app_metadata["tier"] == "premium"
    # A full refund, e.g. one Link grants on its own under Managed Payments.
    full = {**charge, "amount_refunded": 1062, "refunded": True}
    assert _post_event(billing, _event("evt_r2", "charge.refunded", full)).status_code == 200
    assert len(_cancels(billing)) == 1
    assert billing.users["u1"].app_metadata["tier"] == "free"


def test_refund_of_an_already_cancelled_subscription_only_resyncs(billing):
    # Our own non-US / duplicate refunds cancel first; their charge.refunded must not fail.
    _paid_sub(billing)
    billing.stripe.subs["sub_1"]["status"] = "canceled"
    full = {"id": "ch_1", "object": "charge", "payment_intent": "pi_1", "amount": 1062, "amount_refunded": 1062, "refunded": True}
    assert _post_event(billing, _event("evt_r", "charge.refunded", full)).status_code == 200
    assert not _cancels(billing)
    assert billing.users["u1"].app_metadata["tier"] == "free"


def test_dispute_processing_failure_is_retried(billing):
    _paid_sub(billing)
    billing.stripe.fail_subscription_writes = True
    dispute = {"id": "dp_1", "object": "dispute", "charge": "ch_1", "payment_intent": "pi_1"}
    assert _post_event(billing, _event("evt_dp", "charge.dispute.created", dispute)).status_code == 500
    billing.stripe.fail_subscription_writes = False
    assert _post_event(billing, _event("evt_dp", "charge.dispute.created", dispute)).json()["duplicate"] is False
    assert billing.users["u1"].app_metadata["tier"] == "free"


def test_handled_events_include_disputes_and_refunds():
    assert {"charge.dispute.created", "charge.refunded"} <= sb.HANDLED_EVENTS


# --- Stripe test mode (staging) vs live ---------------------------------------------------------
# docs/PAYMENTS_TESTING.md: a test-mode API (sk_test_ / rk_test_) stores its subscriptions as
# environment 'Sandbox'; they grant Premium only to STRIPE_TEST_USER_IDS and never count as a
# sale. Each API ignores webhook events and rows of the other mode.

@pytest.mark.parametrize(
    "key,mode",
    [("sk_test_a", "test"), ("rk_test_a", "test"), ("sk_live_a", "live"), ("rk_live_a", "live"),
     ("pk_live_a", None), ("sk_a", None), (None, None), ("", None)],
)
def test_key_mode_from_prefix(monkeypatch, key, mode):
    monkeypatch.setattr(settings, "STRIPE_SECRET_KEY", key)
    monkeypatch.setattr(settings, "STRIPE_WEBHOOK_SECRET", WHSEC)
    monkeypatch.setattr(settings, "STRIPE_PRICE_MONTHLY", "price_monthly")
    assert sc.key_mode() == mode
    assert sc.test_mode() is (mode == "test")
    # A key of unknown mode keeps billing off (it could store test subscriptions as paid).
    assert sc.billing_enabled() is (mode is not None)


def test_event_mode_matches(monkeypatch):
    monkeypatch.setattr(settings, "STRIPE_SECRET_KEY", "rk_live_x")
    assert sc.event_mode_matches({"livemode": True})
    assert not sc.event_mode_matches({"livemode": False})
    assert not sc.event_mode_matches({})
    assert not sc.event_mode_matches({"livemode": "true"})
    monkeypatch.setattr(settings, "STRIPE_SECRET_KEY", "rk_test_x")
    assert sc.event_mode_matches({"livemode": False})
    assert not sc.event_mode_matches({"livemode": True})


def test_live_api_ignores_test_mode_webhook_events(billing):
    billing.stripe.subs["sub_1"] = _sub()
    for ev in ({**_checkout_done(), "livemode": False}, {k: v for k, v in _checkout_done().items() if k != "livemode"}):
        r = _post_event(billing, ev)
        assert r.status_code == 200 and r.json()["ignored"] == "livemode_mismatch"
    assert not billing.db.rows.get("subscriptions")
    assert not billing.db.rows.get("billing_events")  # not claimed: nothing was applied
    assert not [c for c in billing.stripe.calls if c[1].startswith("/subscriptions")]
    assert billing.users["u1"].app_metadata["tier"] == "free"
    billing.mail.assert_not_awaited()


def test_live_api_stores_live_rows_as_production(billing):
    billing.stripe.subs["sub_1"] = _sub(livemode=True)
    assert _post_event(billing, _checkout_done()).status_code == 200
    assert billing.db.rows["subscriptions"][0]["environment"] == "Production"
    assert billing.users["u1"].app_metadata["tier"] == "premium"


def test_live_api_never_stores_a_test_mode_object_as_paid(billing):
    # Defense in depth: even if a test-mode object reached a live API, it's stored as Sandbox.
    billing.stripe.subs["sub_1"] = _sub(livemode=False)
    assert _post_event(billing, _checkout_done()).status_code == 200
    assert billing.db.rows["subscriptions"][0]["environment"] == "Sandbox"
    assert billing.users["u1"].app_metadata["tier"] == "free"


@pytest.fixture
def test_billing(billing, monkeypatch):
    """The billing API in Stripe test mode, with u1 on STRIPE_TEST_USER_IDS."""
    monkeypatch.setattr(settings, "STRIPE_SECRET_KEY", "rk_test_x")
    monkeypatch.setattr(settings, "STRIPE_TEST_USER_IDS", " U1 , other ")
    return billing


def _test_event(ev):
    return {**ev, "livemode": False}


def test_test_mode_checkout_grants_premium_to_a_test_user_only(test_billing, monkeypatch):
    test_billing.stripe.subs["sub_1"] = _sub(livemode=False)
    assert _checkout(test_billing).status_code == 200
    r = _post_event(test_billing, _test_event(_checkout_done()))
    assert r.status_code == 200 and "ignored" not in r.json()
    row = test_billing.db.rows["subscriptions"][0]
    assert row["environment"] == "Sandbox"
    assert test_billing.users["u1"].app_metadata["tier"] == "premium"
    # Taken off the allowlist: the same test subscription grants nothing.
    assert entitlements.decide_tier_update({"tier": "free"}, [row]) == {"tier": "premium", "premium_source": "stripe"}
    monkeypatch.setattr(settings, "STRIPE_TEST_USER_IDS", "")
    assert entitlements.decide_tier_update({"tier": "free"}, [row]) is None


def test_test_mode_api_ignores_live_webhook_events(test_billing):
    test_billing.stripe.subs["sub_1"] = _sub()
    r = _post_event(test_billing, _checkout_done())  # livemode True
    assert r.status_code == 200 and r.json()["ignored"] == "livemode_mismatch"
    assert not test_billing.db.rows.get("subscriptions")


def test_test_mode_stores_sandbox_even_if_object_says_live(test_billing):
    test_billing.stripe.subs["sub_1"] = _sub(livemode=True)
    _post_event(test_billing, _test_event(_checkout_done()))
    assert test_billing.db.rows["subscriptions"][0]["environment"] == "Sandbox"


def test_test_mode_refuses_accounts_not_on_the_allowlist(test_billing, monkeypatch):
    monkeypatch.setattr(settings, "STRIPE_TEST_USER_IDS", "someone-else")
    assert test_billing.get("/v1/billing/status").json() == {"status": "success", "enabled": False, "test_mode": True}
    assert _checkout(test_billing).status_code == 403
    assert test_billing.post("/v1/billing/portal").status_code == 403
    assert not [c for c in test_billing.stripe.calls if c[1] in ("/checkout/sessions", "/billing_portal/sessions")]


def test_status_reports_test_mode(test_billing):
    assert test_billing.get("/v1/billing/status").json()["test_mode"] is True


def test_live_status_reports_not_test_mode(billing):
    assert billing.get("/v1/billing/status").json()["test_mode"] is False


def test_stripe_sandbox_row_grants_only_with_stripe_allowlist(monkeypatch):
    stripe_row = {"user_id": "u1", "provider": "stripe", "status": "active", "environment": "Sandbox"}
    apple_row = {**stripe_row, "provider": "apple"}
    monkeypatch.setattr(settings, "STRIPE_TEST_USER_IDS", "")
    monkeypatch.setattr(settings, "APPLE_IAP_SANDBOX_USER_IDS", "u1")
    assert not entitlements.subscription_grants_premium(stripe_row)
    assert entitlements.subscription_grants_premium(apple_row)
    monkeypatch.setattr(settings, "STRIPE_TEST_USER_IDS", "u1")
    monkeypatch.setattr(settings, "APPLE_IAP_SANDBOX_USER_IDS", "")
    assert entitlements.subscription_grants_premium(stripe_row)
    assert not entitlements.subscription_grants_premium(apple_row)
    # Live Stripe rows: 'Production' and legacy null both grant.
    for env in ("Production", None):
        assert entitlements.subscription_grants_premium({**stripe_row, "user_id": "x", "environment": env})


def test_stripe_sandbox_founding_never_takes_a_spot(founding_billing, monkeypatch):
    monkeypatch.setattr(settings, "STRIPE_TEST_USER_IDS", "other-0,other-1")
    founding_billing.db.rows["subscriptions"] = _founding_rows(2, environment="Sandbox")
    assert founding_billing.get("/v1/billing/status").json()["founding"] == {"limit": 3, "spots_left": 3}


def test_live_api_skips_sandbox_rows_in_reminders_portal_and_deletion(billing):
    billing.stripe.subs["sub_live"] = _sub(sid="sub_live")
    billing.db.rows["subscriptions"] = [
        _row(provider_subscription_id="sub_test", status="trialing", environment="Sandbox",
             provider_customer_id="cus_test", trial_end=(NOW + timedelta(days=6)).isoformat()),
        _row(provider_subscription_id="sub_test_y", billing_interval="year", environment="Sandbox"),
    ]
    assert asyncio.run(sb.run_reminders(billing.db, NOW)) == {"trial": 0, "renewal": 0, "yearly": 0}
    assert billing.post("/v1/billing/portal").status_code == 404  # no live subscription to manage
    # Deletion never sends a test-mode id or customer to the live key.
    assert asyncio.run(sb.stop_renewals_for_deletion(billing.db, "u1")) == []
    assert not [c for c in billing.stripe.calls if "test" in c[1] or (c[2] or {}).get("customer") == "cus_test"]


def test_test_mode_api_refuses_deleting_an_account_with_a_live_subscription(test_billing):
    test_billing.db.rows["subscriptions"] = [_row(provider_customer_id="cus_1")]  # legacy null = live
    with pytest.raises(sb.BillingError) as exc:
        asyncio.run(sb.stop_renewals_for_deletion(test_billing.db, "u1"))
    assert exc.value.status_code == 409
    assert not test_billing.stripe.calls
    test_billing.db.rows["subscriptions"] = [_row(provider_customer_id="cus_t", environment="Sandbox")]
    test_billing.stripe.subs["sub_1"] = _sub(customer="cus_t")
    assert asyncio.run(sb.stop_renewals_for_deletion(test_billing.db, "u1")) == ["sub_1"]


def test_staging_with_billing_off_still_refuses_deleting_a_live_subscriber(monkeypatch):
    # STRIPE_REQUIRE_TEST_MODE (staging) with billing off (no key or no prices): the guard
    # still runs, so a real subscriber can't be deleted through staging.
    monkeypatch.setattr(settings, "STRIPE_SECRET_KEY", None)
    monkeypatch.setattr(settings, "STRIPE_REQUIRE_TEST_MODE", True)
    db = _Db({})
    db.rows["subscriptions"] = [_row(environment="Production")]
    with pytest.raises(sb.BillingError) as exc:
        asyncio.run(sb.stop_renewals_for_deletion(db, "u1"))
    assert exc.value.status_code == 409
    db.rows["subscriptions"] = [_row(status="canceled"), _row(provider_subscription_id="s2", status="incomplete_expired")]
    assert asyncio.run(sb.stop_renewals_for_deletion(db, "u1")) == []
    monkeypatch.setattr(settings, "STRIPE_REQUIRE_TEST_MODE", False)
    db.rows["subscriptions"] = [_row(environment="Production")]
    assert asyncio.run(sb.stop_renewals_for_deletion(db, "u1")) == []  # production with billing off: unchanged


def test_test_mode_allows_deleting_an_account_whose_live_subscription_ended(test_billing):
    test_billing.db.rows["subscriptions"] = [_row(status="canceled", provider_customer_id="cus_live")]
    assert asyncio.run(sb.stop_renewals_for_deletion(test_billing.db, "u1")) == []
    assert not test_billing.stripe.calls
