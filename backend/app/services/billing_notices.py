"""Billing emails the auto-renewal laws require (sent through resend_service.send_email).

- Acknowledgment after purchase: plan, price, billing frequency, that it renews until
  cancelled, the next charge date (the trial conversion date for a trial), how to cancel
  (CA Bus. & Prof. Code 17602, NY GBL 527-a, ROSCA 15 U.S.C. 8403).
- Trial-ending reminder before a free trial converts, and a renewal reminder 15-30 days
  before each annual renewal (CA B&P 17602 as amended by AB 2863, eff. 2025-07-01;
  NY GBL 527-a). Monthly plans get a yearly "still subscribed" reminder
  (CA B&P 17602).
- Notice of a price change before it applies (CA B&P 17602; NY GBL 527-a).
- Receipts, payment failures and cancellation confirmations.

Copy matches https://astrapheai.com/subscription-terms. Every message says how to cancel.
"""

from __future__ import annotations

import html
from datetime import datetime, timezone
from typing import Optional

SUBSCRIPTION_TERMS_URL = "https://astrapheai.com/subscription-terms"
SUPPORT_EMAIL = "support@astrapheai.com"
CANCEL_STEPS = (
    "To cancel, open the Astraphe AI app or app.astrapheai.com and go to Profile → Subscription → "
    "Manage subscription, then choose Cancel plan. Cancelling online takes a few clicks; you keep "
    "Premium until the end of the period you've paid for and won't be charged again. You can also "
    f"email {SUPPORT_EMAIL} from your account email and we'll cancel for you."
)

PLAN_NAMES = {"month": "Premium Monthly", "year": "Premium Annual"}
PERIOD_WORDS = {"month": "month", "year": "year"}


def money(amount_cents: Optional[int], currency: Optional[str] = "usd") -> str:
    if amount_cents is None:
        return "the plan price"
    cur = (currency or "usd").lower()
    value = f"{amount_cents / 100:,.2f}"
    return f"${value}" if cur == "usd" else f"{value} {cur.upper()}"


def price_phrase(amount_cents: Optional[int], currency: Optional[str], interval: Optional[str]) -> str:
    """'$9.99 per month plus applicable tax'."""
    per = PERIOD_WORDS.get(interval or "", "billing period")
    return f"{money(amount_cents, currency)} per {per}, plus applicable tax"


def day(ts: Optional[datetime]) -> str:
    if ts is None:
        return "the end of your current period"
    return ts.astimezone(timezone.utc).strftime("%B %-d, %Y")


def plan_name(interval: Optional[str], plan: Optional[str] = None) -> str:
    if plan == "founding":
        return "Premium Founding member"
    return PLAN_NAMES.get(interval or "", "Premium")


FOUNDING_TERMS = (
    "As a founding member, you keep this price for as long as this subscription stays active. "
    "If it ends, the founding price can't be restarted."
)


def _render(subject: str, paragraphs: list[str], cancel_steps: bool = True) -> tuple[str, str, str]:
    footer = [
        *([CANCEL_STEPS] if cancel_steps else []),
        f"Subscription Terms: {SUBSCRIPTION_TERMS_URL}",
        "You're receiving this because you have an Astraphe AI subscription. This is a transactional "
        "message about your account, not marketing.",
    ]
    text = "\n\n".join(paragraphs + footer)
    e = html.escape
    body = "".join(
        f'<p style="margin:0 0 14px;font-size:15px;line-height:1.6;color:#EDEBE6;">{e(p)}</p>' for p in paragraphs
    )
    foot = "".join(
        f'<p style="margin:0 0 10px;font-size:13px;line-height:1.5;color:rgba(237,235,230,0.6);">{e(p)}</p>'
        for p in footer
    )
    html_body = f"""<!DOCTYPE html>
<html lang="en">
<body style="margin:0;padding:0;background-color:#0E0E10;font-family:system-ui,-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;">
  <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="background-color:#0E0E10;padding:40px 16px;">
    <tr><td align="center">
      <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="max-width:600px;background-color:#141416;border:1px solid rgba(255,255,255,0.08);border-radius:12px;padding:32px;">
        <tr><td>
          <h1 style="margin:0 0 20px;font-size:20px;font-weight:500;color:#EDEBE6;line-height:1.3;">{e(subject)}</h1>
          {body}
          <hr style="border:0;border-top:1px solid rgba(255,255,255,0.08);margin:20px 0;">
          {foot}
        </td></tr>
      </table>
    </td></tr>
  </table>
</body>
</html>"""
    return subject, text, html_body


def acknowledgment(
    *,
    amount_cents: Optional[int],
    currency: Optional[str],
    interval: Optional[str],
    trial_end: Optional[datetime],
    next_charge: Optional[datetime],
    plan: Optional[str] = None,
) -> tuple[str, str, str]:
    name = plan_name(interval, plan)
    price = price_phrase(amount_cents, currency, interval)
    per = PERIOD_WORDS.get(interval or "", "billing period")
    paras = [f"Thanks for subscribing to Astraphe AI {name}. Here are the terms you agreed to."]
    if trial_end is not None:
        paras.append(
            f"Your free trial ends on {day(trial_end)}. Unless you cancel before then, your subscription "
            f"starts automatically and you'll be charged {price} on {day(trial_end)}, then every {per}."
        )
    else:
        paras.append(f"You're on {name} at {price}. Your next charge is on {day(next_charge)}.")
    paras.append(
        f"Your subscription renews automatically every {per} at the then-current price until you cancel. "
        "We'll email you before any price change takes effect."
    )
    if plan == "founding":
        paras.append(FOUNDING_TERMS)
    return _render(f"Your Astraphe AI {name} subscription", paras)


def trial_ending(
    *, amount_cents, currency, interval, trial_end: Optional[datetime], plan: Optional[str] = None
) -> tuple[str, str, str]:
    price = price_phrase(amount_cents, currency, interval)
    paras = [
        f"Your Astraphe AI free trial ends on {day(trial_end)}.",
        f"Unless you cancel before then, your {plan_name(interval, plan)} subscription starts automatically and "
        f"we'll charge {price} on {day(trial_end)}, then again every {PERIOD_WORDS.get(interval or '', 'period')} "
        "until you cancel.",
    ]
    return _render("Your Astraphe AI free trial is ending soon", paras)


def annual_renewal(*, amount_cents, currency, renews_at: Optional[datetime]) -> tuple[str, str, str]:
    paras = [
        f"Your Astraphe AI Premium Annual subscription renews automatically on {day(renews_at)}.",
        f"On that date we'll charge {price_phrase(amount_cents, currency, 'year')} for another year "
        "unless you cancel before then.",
    ]
    return _render("Your Astraphe AI subscription renews soon", paras)


def yearly_reminder(*, amount_cents, currency, interval) -> tuple[str, str, str]:
    paras = [
        f"This is your yearly reminder that your Astraphe AI {plan_name(interval)} subscription is active.",
        f"You're paying {price_phrase(amount_cents, currency, interval)}. It renews automatically until you cancel.",
    ]
    return _render("Your Astraphe AI subscription is active", paras)


def price_change(
    *, old_cents, new_cents, currency, interval, effective: datetime, details: Optional[str] = None
) -> tuple[str, str, str]:
    per = PERIOD_WORDS.get(interval or "", "billing period")
    paras = [
        f"We're changing the price of Astraphe AI {plan_name(interval)} from {money(old_cents, currency)} to "
        f"{money(new_cents, currency)} per {per} (plus applicable tax).",
        f"The new price applies from your first renewal on or after {day(effective)}. Until then you pay "
        "your current price. If you don't want to pay the new price, cancel before it takes effect.",
    ]
    if details:
        paras.append(details)
    return _render("A change to your Astraphe AI subscription price", paras)


def receipt(*, amount_cents, currency, interval, period_end: Optional[datetime]) -> tuple[str, str, str]:
    paras = [
        f"We charged {money(amount_cents, currency)} (including any tax) for Astraphe AI {plan_name(interval)}.",
        f"This covers your subscription until {day(period_end)}. It renews automatically every "
        f"{PERIOD_WORDS.get(interval or '', 'period')} until you cancel.",
    ]
    return _render("Your Astraphe AI receipt", paras)


def payment_failed(*, amount_cents, currency) -> tuple[str, str, str]:
    paras = [
        f"We couldn't collect {money(amount_cents, currency)} for your Astraphe AI subscription.",
        "We'll retry the charge over the next few days. To update your card, go to Profile → Subscription → "
        "Manage subscription. If payment can't be collected, your subscription ends and your account moves "
        "to the free plan. We don't charge late fees.",
    ]
    return _render("Your Astraphe AI payment didn't go through", paras)


def cancellation(*, access_until: Optional[datetime]) -> tuple[str, str, str]:
    paras = [
        "Your Astraphe AI subscription is cancelled and won't renew. You won't be charged again.",
        f"You keep Premium until {day(access_until)}. After that your account moves to the free plan; "
        "your data stays.",
    ]
    paras.append("Changed your mind? You can subscribe again at any time from Profile → Subscription.")
    return _render("Your Astraphe AI subscription is cancelled", paras, cancel_steps=False)


def not_available(*, refunded: bool) -> tuple[str, str, str]:
    paras = [
        "Astraphe AI subscriptions are available only to residents of the United States, and the billing "
        "address you entered is outside the US, so we cancelled the subscription straight away.",
        "Any payment you made has been refunded to your card." if refunded else
        f"If you were charged, email {SUPPORT_EMAIL} and we'll refund it.",
    ]
    return _render("We couldn't start your Astraphe AI subscription", paras, cancel_steps=False)


def duplicate(*, refunded: bool) -> tuple[str, str, str]:
    paras = [
        "You already have an Astraphe AI subscription, so we cancelled the second one you just started.",
        "Its payment has been refunded to your card." if refunded else
        f"If you were charged for it, email {SUPPORT_EMAIL} and we'll refund it.",
        "Your existing subscription is unchanged.",
    ]
    return _render("We cancelled a duplicate Astraphe AI subscription", paras)
