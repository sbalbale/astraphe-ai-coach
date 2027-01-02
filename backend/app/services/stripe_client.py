"""Minimal Stripe REST client (httpx) and webhook signature check.

The official `stripe` Python library is not in backend/requirements.lock, so this talks
to the REST API with httpx (already a dependency). Only the handful of calls billing
needs are here. Every request pins STRIPE_API_VERSION so responses keep the shape the
code reads; create the webhook endpoint with the same API version (see docs/BILLING.md).

Nothing here runs unless STRIPE_SECRET_KEY is set (see `billing_enabled`).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import time
from typing import Any, Optional

import httpx

from app.config import settings

logger = logging.getLogger(__name__)

STRIPE_API_BASE = "https://api.stripe.com/v1"
# Pinned. Basil (2025-03-31) or later is required for Managed Payments. In basil the
# subscription period dates live on the subscription items, an invoice's subscription is
# parent.subscription_details.subscription, and its payment intent is under payments.
# The webhook endpoint must use the same version, so events have the same shape.
STRIPE_API_VERSION = "2025-03-31.basil"
SIGNATURE_TOLERANCE_SECONDS = 300


class StripeError(Exception):
    """A Stripe API call failed. status is the HTTP status (0 for a network error)."""

    def __init__(self, message: str, status: int = 0, code: Optional[str] = None):
        super().__init__(message)
        self.status = status
        self.code = code


TEST_KEY_PREFIXES = ("sk_test_", "rk_test_")
LIVE_KEY_PREFIXES = ("sk_live_", "rk_live_")


def key_mode() -> Optional[str]:
    """'test' or 'live', from the STRIPE_SECRET_KEY prefix (sk_/rk_ + test_/live_). None when
    no key is set or the prefix is unknown: billing then stays off, because a key of unknown
    mode could store test-mode subscriptions as if they were paid (docs/PAYMENTS_TESTING.md)."""
    key = (settings.STRIPE_SECRET_KEY or "").strip()
    if key.startswith(TEST_KEY_PREFIXES):
        return "test"
    if key.startswith(LIVE_KEY_PREFIXES):
        return "live"
    return None


def test_mode() -> bool:
    """This API talks to Stripe test mode / a Stripe Sandbox: no real money moves."""
    return key_mode() == "test"


def billing_enabled() -> bool:
    """Web billing is on only with a secret key of a known mode (test or live), a webhook
    secret and at least one price."""
    return bool(
        key_mode() is not None
        and settings.STRIPE_WEBHOOK_SECRET
        and (settings.STRIPE_PRICE_MONTHLY or settings.STRIPE_PRICE_ANNUAL)
    )


def event_mode_matches(event: dict) -> bool:
    """A webhook event's livemode matches this API's key: a live API never applies a
    test-mode event and a test API never applies a live one. An event without a boolean
    livemode doesn't match (Stripe always sends it)."""
    live = event.get("livemode")
    if not isinstance(live, bool) or key_mode() is None:
        return False
    return live == (key_mode() == "live")


def encode_form(params: dict[str, Any], prefix: str = "") -> list[tuple[str, str]]:
    """Stripe's bracketed form encoding: {"a": {"b": 1}, "l": [{"x": 2}]} ->
    a[b]=1, l[0][x]=2. Booleans become "true"/"false"; None is skipped."""
    out: list[tuple[str, str]] = []
    for key, value in params.items():
        name = f"{prefix}[{key}]" if prefix else str(key)
        if value is None:
            continue
        if isinstance(value, dict):
            out.extend(encode_form(value, name))
        elif isinstance(value, (list, tuple)):
            for i, item in enumerate(value):
                if isinstance(item, dict):
                    out.extend(encode_form(item, f"{name}[{i}]"))
                else:
                    out.append((f"{name}[{i}]", _scalar(item)))
        else:
            out.append((name, _scalar(value)))
    return out


def _scalar(v: Any) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    return str(v)


async def request(
    method: str,
    path: str,
    params: Optional[dict[str, Any]] = None,
    *,
    idempotency_key: Optional[str] = None,
) -> dict:
    """Call the Stripe API; returns the decoded JSON object or raises StripeError."""
    if not settings.STRIPE_SECRET_KEY:
        raise StripeError("Stripe is not configured")
    headers = {
        "Authorization": f"Bearer {settings.STRIPE_SECRET_KEY}",
        "Stripe-Version": STRIPE_API_VERSION,
    }
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key
    form = encode_form(params or {})
    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            if method.upper() == "GET":
                r = await client.get(f"{STRIPE_API_BASE}{path}", params=form, headers=headers)
            else:
                r = await client.request(method.upper(), f"{STRIPE_API_BASE}{path}", data=dict(form) if form else None, headers=headers)
    except httpx.HTTPError as e:
        raise StripeError(f"Stripe unreachable: {type(e).__name__}") from e
    try:
        body = r.json()
    except ValueError:
        body = {}
    if r.status_code >= 400:
        err = (body or {}).get("error") or {}
        raise StripeError(str(err.get("message") or f"Stripe error {r.status_code}"), r.status_code, err.get("code"))
    return body


def verify_webhook(payload: bytes, sig_header: Optional[str], secret: Optional[str], now: Optional[float] = None) -> dict:
    """Check a Stripe-Signature header (t=..., v1=...) against the raw body and return the
    parsed event. Raises ValueError on a missing/invalid/stale signature or bad JSON."""
    if not secret:
        raise ValueError("webhook secret not configured")
    if not sig_header:
        raise ValueError("missing Stripe-Signature")
    timestamp: Optional[str] = None
    signatures: list[str] = []
    for part in sig_header.split(","):
        k, _, v = part.strip().partition("=")
        if k == "t":
            timestamp = v
        elif k == "v1":
            signatures.append(v)
    if not timestamp or not signatures:
        raise ValueError("malformed Stripe-Signature")
    try:
        ts = int(timestamp)
    except ValueError as e:
        raise ValueError("malformed timestamp") from e
    if abs((now if now is not None else time.time()) - ts) > SIGNATURE_TOLERANCE_SECONDS:
        raise ValueError("signature timestamp outside tolerance")
    expected = hmac.new(secret.encode(), f"{timestamp}.".encode() + payload, hashlib.sha256).hexdigest()
    if not any(hmac.compare_digest(expected, s) for s in signatures):
        raise ValueError("signature mismatch")
    try:
        event = json.loads(payload)
    except ValueError as e:
        raise ValueError("invalid JSON") from e
    if not isinstance(event, dict) or not event.get("id") or not event.get("type"):
        raise ValueError("not a Stripe event")
    return event


def sign_payload(payload: bytes, secret: str, timestamp: Optional[int] = None) -> str:
    """Build a Stripe-Signature header for a payload (tests and local replay only)."""
    ts = int(timestamp if timestamp is not None else time.time())
    sig = hmac.new(secret.encode(), f"{ts}.".encode() + payload, hashlib.sha256).hexdigest()
    return f"t={ts},v1={sig}"
