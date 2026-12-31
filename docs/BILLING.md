# Web billing (Stripe)

Premium can be bought on the web through Stripe. Billing is **off** unless the server has
`STRIPE_SECRET_KEY`, `STRIPE_WEBHOOK_SECRET` and at least one of `STRIPE_PRICE_MONTHLY` /
`STRIPE_PRICE_ANNUAL`. With billing off, `/v1/billing/status` returns `{"enabled": false}`,
every other billing route returns 404, no reminder loop runs, and `/upgrade` keeps the
no-card 14-day trial and "Request Premium" flow.

The iOS app never shows Stripe Checkout (Apple in-app purchase comes separately).

## Code

| Piece | File |
| --- | --- |
| Routes: status, checkout, portal, webhook, admin price-change notice | `backend/app/routers/billing.py` |
| Checkout, portal, webhook handling, reminders, deletion | `backend/app/services/stripe_billing.py` |
| Stripe REST client (httpx) and webhook signature check | `backend/app/services/stripe_client.py` |
| Subscriptions → account tier (the only writer of billing premium) | `backend/app/services/entitlements.py` |
| Emails (acknowledgment, reminders, receipts, notices) | `backend/app/services/billing_notices.py`, sent with `resend_service.send_email` |
| Tables `subscriptions`, `billing_events` | `supabase/migrations/20261231232004_subscriptions.sql` |
| Upgrade page, plan picker, terms and consent box | `mobile/src/routes/upgrade/` |

The official `stripe` Python package is not in `backend/requirements.lock`, so the client
calls the REST API with `httpx` and pins `Stripe-Version: 2024-06-20`.

## How the tier is decided

The tier stays in GoTrue `app_metadata.tier` (mirrored to `athletes.tier`), and every
premium gate still uses `tiers.has_premium_access`. `entitlements.sync_user_entitlement`
runs after each subscription change:

- A subscription in `active`, `trialing` or `past_due` makes the account `premium` and
  sets `app_metadata.premium_source` to the provider (`stripe`, later `apple`).
- When no subscription grants access, only premium with a `premium_source` is removed. The
  account goes back to its no-card trial if `trial_ends_at` is still ahead, else to free.
- Premium granted by an admin (no `premium_source`) is never removed by billing. Existing
  users keep exactly the access they had.

## Stripe dashboard setup

1. **Products and prices**: one product "Astraphe Premium" with a monthly and a yearly
   recurring USD price (`interval_count` 1). Put the price ids in `STRIPE_PRICE_MONTHLY`
   and `STRIPE_PRICE_ANNUAL`. Set each price's tax behavior to *exclusive*.
2. **Stripe Tax**: turn it on and add your origin address. Add a Massachusetts
   registration, because MA taxes SaaS at 6.25%. Use product tax code `txcd_10103001`
   (SaaS, business use) or `txcd_10103000` (personal use). Add other states as you cross
   their thresholds.
3. **Customer Portal** (Settings → Billing → Customer portal): allow cancelling
   subscriptions (at period end), updating payment methods and switching between the two
   prices. Don't add a retention offer that blocks cancelling. Link the Terms and Privacy
   pages.
4. **Webhook endpoint**: `https://<api host>/v1/billing/stripe/webhook`, API version
   **2024-06-20**, with these events:
   `checkout.session.completed`, `customer.subscription.created`,
   `customer.subscription.updated`, `customer.subscription.deleted`,
   `customer.subscription.trial_will_end`, `invoice.paid`, `invoice.payment_failed`.
   Put its signing secret in `STRIPE_WEBHOOK_SECRET`.
5. **US only**: Checkout requires a billing address. A completed checkout whose billing
   country isn't `US` is cancelled and refunded right away, and the user gets an email.
   Also add a Radar rule, `Block if :card_country: != 'US'`, so it rarely gets that far.
6. **Smart Retries** (Billing → Revenue recovery): keep the default, then cancel the
   subscription if all retries fail. `past_due` keeps access while retries run.

## Auto-renewal law checklist

| Requirement | Where |
| --- | --- |
| Clear and conspicuous terms next to the button: price, frequency, renews until cancelled, how to cancel, trial end date and price (CA B&P 17602, NY GBL 527-a, ROSCA, 15 U.S.C. 8403) | `WebSubscribe.svelte`, `lib/utils/billing.ts`. Also shown on Stripe's page through `custom_text.submit` |
| Separate, unticked affirmative consent (CA B&P 17602, ROSCA, 15 U.S.C. 8403) | Checkbox in `WebSubscribe.svelte`. The server refuses checkout without `consent: true` and the current `BILLING_TERMS_VERSION`, and stores `consent_at` and the terms version on the subscription |
| Acknowledgment with terms and cancellation instructions (CA B&P 17602, NY GBL 527-a) | Email on `checkout.session.completed` |
| Online, one-click cancellation (CA B&P 17602, ROSCA, 15 U.S.C. 8403, FTC) | Customer Portal through "Manage subscription" (Profile → Subscription) |
| Trial-ending reminder | Sweep sends it 5–7 days before `trial_end`. Stripe's `trial_will_end` event (3 days before) is a fallback that sends only if the sweep didn't |
| Annual renewal reminder 15–30 days before (CA B&P 17602, NY GBL 527-a) | Sweep, for yearly plans |
| Yearly reminder for every plan (CA B&P 17602) | Sweep, monthly plans, once per year since the start |
| Price-change notice before it applies (CA B&P 17602) | `POST /v1/billing/admin/price-change-notice` (admin) |
| Cancellation confirmation | Email when `cancel_at_period_end` turns on |

**Trial length.** `STRIPE_TRIAL_DAYS` defaults to 0. Every new account already gets the
no-card 14-day trial, which never charges. If you set a card trial, it must be at least 8
days, and it's offered only to accounts that never had the app trial. Values from 1 to 7
are ignored, so the reminder never lands on the day of signup. The reminder goes out 5 to 7 days before the trial converts. That's within the
3 to 21 day window California requires for trials longer than 31 days, and meets the
"at least 5 days" promise in the Subscription Terms. Don't set a trial longer than 21 days
without changing `TRIAL_REMINDER_DAYS`.

**Changing a price.**
1. Create the new Price in Stripe.
2. At least 30 days before anyone moves to it, call
   `POST /v1/billing/admin/price-change-notice` with
   `{price_id: <old>, new_amount_cents, effective_date}`. It emails every active
   subscriber on the old price, once per subscription.
3. After `effective_date`, move the subscriptions to the new price, effective at each
   one's next renewal (`proration_behavior=none`).

## Account deletion

`DELETE /v1/athlete` handles web subscriptions in two steps. First, before anything else
is deleted, every live subscription is set to `cancel_at_period_end`. That covers the ones
in `subscriptions` and any others on the user's Stripe customers. If Stripe can't be
reached, the deletion stops with a 503, so a subscription never outlives the account.
Second, once the user is deleted, the subscriptions are cancelled immediately, without a
refund (Subscription Terms Section 5). Their `subscriptions` rows are deleted with the
account (cascade). Stripe keeps its own invoice records, which you need for sales tax.

**Two checkouts.** If someone finishes two Checkout sessions (two tabs or devices), the
second subscription is cancelled and refunded as soon as it completes, and they get an
email.

**Amounts.** Emails and the subscription card show the price's list amount. Don't give
subscribers coupons, or those amounts will be wrong.

## Idempotency

Each subscription row stores `synced_at`, the time it was last read from Stripe. A write
from an older read is skipped, so two events handled at once can't leave a stale status.

Every webhook event is claimed in `billing_events` as `evt:<id>` before it's processed. If
processing fails, the claim is released and the route returns 500, so Stripe retries the
event. Each email is claimed separately as `mail:<kind>:<subscription>:<period>`, so
retries, several API replicas and the sweep never send the same email twice. If an email
fails to send, its claim is released. A webhook then returns 500, so Stripe redelivers the
event, and a reminder is sent by the next sweep. If email delivery is off
(`EMAIL_DELIVERY`), nothing is retried.
