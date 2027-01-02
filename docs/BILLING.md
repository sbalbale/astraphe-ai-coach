# Web billing (Stripe)

Premium can be bought on the web through Stripe. Billing is **off** unless the server has
`STRIPE_SECRET_KEY`, `STRIPE_WEBHOOK_SECRET` and at least one of `STRIPE_PRICE_MONTHLY` /
`STRIPE_PRICE_ANNUAL`. With billing off, `/v1/billing/status` returns `{"enabled": false}`,
every other billing route returns 404, no reminder loop runs, and `/upgrade` keeps the
no-card 14-day trial and "Request Premium" flow.

The iOS app never shows Stripe Checkout. It sells Premium through Apple in-app purchase
instead; see [Apple in-app purchase (iOS)](#apple-in-app-purchase-ios).

**Testing:** never test with live keys or a real card. Use Stripe test mode on the staging
stack and TestFlight for iOS: [PAYMENTS_TESTING.md](PAYMENTS_TESTING.md) lists every free
test path and what a live test really costs.

## Plans and pricing rules

| Plan | Web (Stripe) | iOS (App Store) | Notes |
| --- | --- | --- | --- |
| Free | $0 | $0 | Data sync, dashboards, readiness, history import, data export and account deletion. **No AI coach.** |
| 14-day trial | $0, no card | $0, no card | Every new account. Everything in Premium, AI coach included. Becomes Free when it ends. |
| Premium Monthly | $9.99/month | $10.99/month | |
| Premium Annual | $79.99/year | $89.99/year | About 33% off twelve months of Monthly. |
| Founding member | $59.99/year | $67.99/year | Annual, first `FOUNDING_MEMBER_LIMIT` (100) subscribers only, price kept while the subscription stays active. |

**iOS prices are higher than web prices** to cover Apple's commission (15% under the Small
Business Program). Both give exactly the same Premium. On the US storefront the iOS app's
"Subscribe on the web" link says so: "Save on the web — from $9.99/month", with the web
monthly price taken from `/v1/billing/status` (Stripe), or "Subscribe on the web for a lower
price" when the web price isn't available. That link relies on the US link-out rules (App
Review Guidelines 3.1.1(a) and 3.1.3, after the *Epic v. Apple* injunction); re-check them
before each App Review submission.

The amounts above live in Stripe and App Store Connect, not in the code. The server reads
price and product ids from its settings, and the app shows the amount Stripe or StoreKit
reports. To change a price, see "Changing a price" below.

**The AI coach is Premium-only.** Free accounts can read and delete their existing chats
(access and deletion rights) but can't start a chat or send a message. Every premium gate
uses `tiers.has_premium_access`, which is true for `premium` and an unexpired `trial`.

### Founding-member plan

- Off unless `STRIPE_PRICE_FOUNDING` (web) and/or `APPLE_IAP_PRODUCT_FOUNDING` (iOS) is set.
  `FOUNDING_MEMBER_LIMIT` (default 100) is one shared count across web and App Store.
- **What takes a spot**: every subscription ever paid on the founding plan
  (`subscriptions.founding_paid_at`, set the first time it's `active` and never cleared; a
  failed first charge after a card trial, `past_due`, doesn't count on its own), plus any founding subscription that grants access but hasn't been charged yet (a
  card trial), so a spot can't be sold twice meanwhile. A checkout that was never paid
  (`incomplete`, `incomplete_expired`) doesn't take one. An App Store **Sandbox** purchase
  (App Review, TestFlight; `environment = 'Sandbox'`) never takes a spot, never sets
  `founding_paid_at` and doesn't stop that account buying a real one later. Code:
  `backend/app/services/founding.py`.
- **A lapsed founding member doesn't free their spot and can't rejoin at the founding
  price.** An account that ever had a founding subscription (web or Apple) isn't offered the
  plan again, and web checkout refuses it. They can subscribe at the regular prices.
- **Switching plans**: a founding member who moves to Monthly or Annual (Customer Portal, or
  a crossgrade in the same Apple subscription group) keeps their spot used and loses the
  founding price for good.
- **Where it's offered**: `/v1/billing/status` and `/v1/billing/apple/status` list the
  founding plan, with `founding: {limit, spots_left}`, only while spots are left and this
  account never had one. `/upgrade` then shows a third option, "Founding member", with
  "Locked in while you stay subscribed · N spots left" and the price from Stripe / StoreKit.
- **Checkout re-checks** availability and eligibility on the server (409 when sold out or
  already used). Stripe Checkout and the App Store sheet aren't reservations, so two people
  buying the last spot at the same moment can both get it: the count can end a few over the
  limit, never under.
- **Apple can't be refused at purchase time.** A founding purchase that reaches the server
  after the limit (someone who had the sheet open, or a crossgrade from iOS Settings, which
  lists every product in the group) is still honored: Apple has already charged. The same
  goes for a lapsed Apple founding member who resubscribes to the founding product from iOS
  Settings while it's still on sale: the "can't rejoin" rule is enforced on the web and in
  the app's own purchase screen, not in Apple's sheets. Such purchases are logged as
  warnings (`founding: ... already had founding pricing` / `paid past the limit`). Once the
  spots are gone, take the founding product off sale in App Store Connect (see setup below).
- **Stopping early / keeping the ids.** Keep `STRIPE_PRICE_FOUNDING` and
  `APPLE_IAP_PRODUCT_FOUNDING` set for as long as any founding subscriber exists: they're
  how their renewals, cancellations and refunds are recognized (an unknown Apple product's
  notifications are ignored). To stop selling before the limit, set
  `FOUNDING_MEMBER_LIMIT=0`. The Apple founding product is sold alongside the monthly /
  annual products; on its own it doesn't turn Apple billing on.

### Who pays (minors)

Account holders 13 to 17 may subscribe, but someone has to agree to pay.

- **Web**: next to the auto-renewal consent box, a second required, unticked box:
  "I'm 18 or older, or I'm the parent or guardian of this account holder and I agree to the
  Subscription Terms on their behalf." When the account holder is under 18 (from the date of
  birth, the same `age_band` the consent gate uses), the box reads only "I'm the parent or
  guardian of this account holder and I agree to the Subscription Terms on their behalf."
  The server returns the wording (`payer_ack_role`, `payer_ack_text` in `/v1/billing/status`),
  refuses checkout without `payer_ack: true`, and stores `payer_ack_at` and `payer_ack_role`
  (`adult_or_guardian` or `guardian`) on the subscription row, next to `consent_at` and
  `consent_terms_version` (carried in the Stripe subscription metadata, like consent).
- **Apple**: no extra screen. Apple's own payment rules apply: a child's Apple ID in Family
  Sharing with **Ask to Buy** sends the purchase to the parent or guardian to approve, and
  Apple charges the family organizer's payment method.

### Setup: prices, products and settings

1. **Stripe** (Products → "Astraphe AI Premium"): create three recurring USD prices, all
   `interval_count` 1, tax behavior *exclusive*:
   - $9.99 per month → `STRIPE_PRICE_MONTHLY`
   - $79.99 per year → `STRIPE_PRICE_ANNUAL`
   - $59.99 per year, nickname "Founding member" → `STRIPE_PRICE_FOUNDING`

   In the **Customer Portal**, allow switching between the Monthly and Annual prices only.
   Don't add the founding price to the portal's plan switching, or anyone could switch to it
   without the spot check.
2. **App Store Connect**: in the one "Astraphe Premium" subscription group, three
   auto-renewable subscriptions:
   - `com.astraphe.premium.monthly`, 1 month, $10.99 → `APPLE_IAP_PRODUCT_MONTHLY`
   - `com.astraphe.premium.annual`, 1 year, $89.99 → `APPLE_IAP_PRODUCT_ANNUAL`
   - `com.astraphe.premium.founding`, 1 year, $67.99, display name "Founding member" →
     `APPLE_IAP_PRODUCT_FOUNDING`

   These are higher than the web prices on purpose (Apple's fee); see the table above.
   Rank the founding product at the same level as Annual. When the founding spots run out,
   remove the founding product from sale (Pricing and Availability → remove from all
   territories). Existing founding subscribers keep renewing at their price; new people can't
   buy or crossgrade to it.
3. **Server settings**: set the ids above, and `FOUNDING_MEMBER_LIMIT` if it isn't 100.
   Restart the API. `/upgrade` shows the founding option only while spots are left.

## Code

| Piece | File |
| --- | --- |
| Routes: status, checkout, portal, webhook, admin price-change notice | `backend/app/routers/billing.py` |
| Founding-member spots (count, eligibility, first charge) | `backend/app/services/founding.py` |
| Checkout, portal, webhook handling, reminders, deletion | `backend/app/services/stripe_billing.py` |
| Stripe REST client (httpx) and webhook signature check | `backend/app/services/stripe_client.py` |
| Subscriptions → account tier (the only writer of billing premium) | `backend/app/services/entitlements.py` |
| Emails (acknowledgment, reminders, receipts, notices) | `backend/app/services/billing_notices.py`, sent with `resend_service.send_email` |
| Tables `subscriptions`, `billing_events` | `supabase/migrations/20261231232004_subscriptions.sql` |
| Founding plan, `founding_paid_at`, payer acknowledgment columns | `supabase/migrations/20270101023336_pricing_founding_payer_ack.sql` |
| Upgrade page, plan picker, terms and consent box | `mobile/src/routes/upgrade/` |

The official `stripe` Python package is not in `backend/requirements.lock`, so the client
calls the REST API with `httpx` and pins `Stripe-Version: 2025-03-31.basil`.

## How the tier is decided

The tier stays in GoTrue `app_metadata.tier` (mirrored to `athletes.tier`), and every
premium gate still uses `tiers.has_premium_access`. `entitlements.sync_user_entitlement`
runs after each subscription change:

- A subscription in `active`, `trialing` or `past_due` makes the account `premium` and
  sets `app_metadata.premium_source` to the provider (`stripe` or `apple`). An App Store
  Sandbox subscription (`environment = 'Sandbox'`) counts only for the accounts in
  `APPLE_IAP_SANDBOX_USER_IDS`; see [Sandbox](#signature-verification). A Stripe
  test-mode subscription is also stored as `environment = 'Sandbox'` and counts only for
  `STRIPE_TEST_USER_IDS`; see [Stripe test mode](#stripe-test-mode-staging). Live Stripe
  rows are `Production` (or null, if stored before the mode was recorded).
- When no subscription grants access, only premium with a `premium_source` is removed. The
  account goes back to its no-card trial if `trial_ends_at` is still ahead, else to free.
- Premium granted by an admin (no `premium_source`) is never removed by billing. Existing
  users keep exactly the access they had.

## Stripe dashboard setup

1. **Products and prices**: one product "Astraphe AI Premium" with a monthly ($9.99), a yearly
   ($79.99) and, optionally, a founding yearly ($59.99) recurring USD price
   (`interval_count` 1). Put the price ids in `STRIPE_PRICE_MONTHLY`, `STRIPE_PRICE_ANNUAL`
   and `STRIPE_PRICE_FOUNDING`. Set each price's tax behavior to *exclusive*. See
   [Setup: prices, products and settings](#setup-prices-products-and-settings).
2. **Tax**: with [Managed Payments](#managed-payments-stripe-as-merchant-of-record) (what
   production uses), Stripe collects and remits sales tax itself, so you register nowhere.
   Give the product tax code `txcd_10105001` (AI as a Service, cloud-based, personal use),
   which Managed Payments accepts. Without Managed Payments you'd turn on Stripe Tax, add a
   Massachusetts registration (MA taxes SaaS at 6.25%) and more states as you cross their
   thresholds.
3. **Customer Portal** (Settings → Billing → Customer portal): allow cancelling
   subscriptions (at period end), updating payment methods and switching between the
   Monthly and Annual prices (never the founding price). Don't add a retention offer that blocks cancelling. Link the Terms and Privacy
   pages.
4. **Webhook endpoint**: `https://<api host>/v1/billing/stripe/webhook`, API version
   **2025-03-31.basil** (the same version `stripe_client.STRIPE_API_VERSION` pins, so event
   payloads have the shape the code reads), with these events:
   `checkout.session.completed`, `customer.subscription.created`,
   `customer.subscription.updated`, `customer.subscription.deleted`,
   `customer.subscription.trial_will_end`, `invoice.paid`, `invoice.payment_failed`,
   `charge.dispute.created`, `charge.refunded`.
   Put its signing secret in `STRIPE_WEBHOOK_SECRET`. An endpoint created before the last
   two were handled must have them added (Workbench → Webhooks → the endpoint → Edit
   events), or chargebacks and refunds won't end Premium.
   **API key**: a restricted key with Checkout Sessions (write), Customer Portal (write),
   Subscriptions (write), Charges and Refunds (write), Invoices (read; also covers listing
   invoice payments), Payment Intents (read), Prices (read), Customers (read).
5. **US only**: Checkout requires a billing address. A completed checkout whose billing
   country isn't `US` is cancelled and refunded right away, and the user gets an email.
   Also add a Radar rule, `Block if :card_country: != 'US'`, so it rarely gets that far.
6. **Smart Retries** (Billing → Revenue recovery): keep the default, then cancel the
   subscription if all retries fail. `past_due` keeps access while retries run.

### Chargebacks and refunds

A chargeback or a full refund ends Premium at once, instead of at the end of the paid
period:

- **`charge.dispute.created`**: the subscription the disputed payment was for is cancelled
  immediately, without a refund (the dispute already takes the money back), and re-synced,
  so the tier drops.
- **`charge.refunded`** with the charge fully refunded (`refunded: true`): the same. That
  covers a refund made in the Dashboard, the app's own non-US / duplicate refunds (those
  subscriptions are already cancelled, so they're only re-synced) and, with
  [Managed Payments](#managed-payments-stripe-as-merchant-of-record), a refund Link grants
  on its own within 60 days. A partial refund keeps the subscription.
- **Finding the subscription** (API version basil): Charge and PaymentIntent no longer
  have an `invoice` field, and Invoice no longer has `payment_intent`. The link is the
  InvoicePayment object. The handler takes the charge's (or dispute's) `payment_intent`
  (a dispute without one is looked up with `GET /v1/charges/:id`), lists
  `GET /v1/invoice_payments?payment[type]=payment_intent&payment[payment_intent]=pi_…`,
  reads each invoice and takes `parent.subscription_details.subscription`. A payment that
  isn't an invoice's (no invoice payment) is ignored.
- **Idempotent**: the event is claimed as `evt:<id>` like every other; an already ended
  subscription (`canceled`, `incomplete_expired`) is only re-synced; the cancel call has
  the idempotency key `dispute-cancel-<sub>` / `refund-cancel-<sub>`. A failure releases
  the claim and Stripe retries.
- No email is sent: the customer started the dispute or got the refund, and Stripe/Link
  (the merchant of record under Managed Payments) tells them about it.

## Managed Payments (Stripe as merchant of record)

With `STRIPE_MANAGED_PAYMENTS=true`, Stripe (through Link) is the seller of record. It
calculates, collects and remits sales tax, screens fraud, handles disputes and answers
payment questions. Astraphe AI still owns the product, the price and the app's own
consent and reminder emails.

**Turn it on**
1. Stripe Dashboard → Settings → Managed Payments: enable it and accept the terms.
2. Give every product an eligible tax code (`txcd_10105001`).
3. Set `STRIPE_MANAGED_PAYMENTS=true` and restart the API. Only checkouts started after
   that use it; older subscriptions stay as they were.

**What changes in the code** (`stripe_billing.create_checkout`)
- Checkout sends `managed_payments[enabled]=true`.
- It leaves out what Stripe controls or refuses: `automatic_tax`, `customer_update` and
  `custom_text`. Stripe refuses `custom_text` entirely, so the renewal terms appear only on
  `/upgrade`, next to the consent checkbox. Stripe's page adds its own line under the
  button: "By subscribing, you authorize Link to charge you until you cancel".
- The `invoice.paid` receipt email is skipped, because Link emails every receipt. The
  acknowledgment, cancellation, payment-failed and reminder emails are still sent.

**What Stripe/Link does on its own**
- Emails receipts, the trial-start and trial-ending notices, and a renewal notice before
  each yearly anniversary.
- Customers can also manage the subscription at link.com. The Customer Portal still works.
- Card statements read `LINK.COM* <statement descriptor>`. Set the descriptor in Settings →
  Public details.
- Link may refund a customer within 60 days. Automatic approval is on by default; change it
  in Settings → Managed Payments → Refunds. A full refund fires `charge.refunded`, which
  ends the subscription and Premium at once (see
  [Chargebacks and refunds](#chargebacks-and-refunds)).
- Adaptive Pricing (local-currency display) is always on.

**Tested in the sandbox (2027-01-01)**: checkout with a Massachusetts address charged
$9.99 + $0.62 tax; the real events replayed through the signed webhook path made the
account Premium and sent one acknowledgment; the portal session opened; cancel at period
end kept Premium and sent the cancellation email; cancel-and-refund refunded the full
$10.61 and moved the account back to free.

## Stripe test mode (staging)

The key prefix decides the mode: `sk_test_` / `rk_test_` is test mode, `sk_live_` /
`rk_live_` live; any other key keeps billing off. A test-mode API:

- stores every subscription with `environment = 'Sandbox'` (a live API stores
  `Production`; older live rows have null, which also means live);
- grants Premium from those rows only to `STRIPE_TEST_USER_IDS`, and refuses Checkout and
  the Portal (403) and shows no plans to anyone else;
- never counts them toward founding spots.

Each API ignores webhook events whose `livemode` doesn't match its key (200, logged as an
error), and only reads, reminds, opens the Portal for and cancels rows of its own mode.
`STRIPE_REQUIRE_TEST_MODE=true` makes the API refuse to start with a live key. The staging
stack and how to use it: [PAYMENTS_TESTING.md](PAYMENTS_TESTING.md).

## Auto-renewal law checklist

| Requirement | Where |
| --- | --- |
| Clear and conspicuous terms next to the button: price, frequency, renews until cancelled, how to cancel, trial end date and price (CA B&P 17602, NY GBL 527-a, ROSCA, 15 U.S.C. 8403) | `WebSubscribe.svelte`, `lib/utils/billing.ts`. Without Managed Payments, also shown on Stripe's page through `custom_text.submit` |
| Separate, unticked affirmative consent (CA B&P 17602, ROSCA, 15 U.S.C. 8403) | Checkbox in `WebSubscribe.svelte`. The server refuses checkout without `consent: true` and the current `BILLING_TERMS_VERSION`, and stores `consent_at` and the terms version on the subscription |
| Payer acknowledgment: an adult, or the parent or guardian of a minor account holder, agrees to pay | Second checkbox in `WebSubscribe.svelte`. The server refuses checkout without `payer_ack: true` and stores `payer_ack_at` and `payer_ack_role`. See [Who pays (minors)](#who-pays-minors) |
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

## Apple in-app purchase (iOS)

The iOS app sells the same Premium, at higher App Store prices (see
[Plans and pricing rules](#plans-and-pricing-rules)), through StoreKit 2 auto-renewable subscriptions. It is
**off** unless the server has `APPLE_IAP_BUNDLE_ID` and at least one of
`APPLE_IAP_PRODUCT_MONTHLY` / `APPLE_IAP_PRODUCT_ANNUAL`. With it off,
`/v1/billing/apple/status` returns `{"enabled": false}`, every other Apple route returns 404,
no sweep runs, and the iOS app keeps the trial and "Request Premium" flow.

| Piece | File |
| --- | --- |
| Routes: status, transactions (purchase / restore), App Store Server Notifications v2 | `backend/app/routers/billing_apple.py` |
| Verification, linking, storage, expiry sweep | `backend/app/services/apple_iap.py` |
| JWS + `x5c` chain check against Apple Root CA - G3 | `backend/app/services/apple_jws.py`, `backend/app/services/apple_certs/AppleRootCA-G3.cer` |
| `subscriptions.environment` column, sweep index | `supabase/migrations/20261231232856_subscriptions_apple.sql` |
| StoreKit wrapper (`@capgo/native-purchases`) | `mobile/src/lib/iap/appleIap.ts` |
| Purchase UI, disclosures, consent box, Restore Purchases, US web link | `mobile/src/routes/upgrade/AppleSubscribe.svelte`, `mobile/src/lib/utils/appleBilling.ts` |
| Delete-account note | `mobile/src/routes/profile/delete-account/+page.svelte` |

**Plugin.** [`@capgo/native-purchases`](https://github.com/Cap-go/capacitor-native-purchases)
8.11.2 (MPL-2.0). Its 8.x line targets Capacitor 8 (the app's version; 9.x needs Capacitor
9), it's actively maintained, ships Swift Package Manager support, and uses StoreKit 2: it
returns `jwsRepresentation`, takes an `appAccountToken`, and exposes `Storefront.current`,
Restore Purchases and the system subscription-management sheet. `cordova-plugin-purchase`
was ruled out because its iOS adapter is built on the original StoreKit and an app receipt,
not StoreKit 2's signed transactions. RevenueCat's plugin needs a third-party service that
would receive purchase data. After `pnpm install`, run `npx cap sync ios` on a Mac; the
package is already listed in `ios/App/CapApp-SPM/Package.swift`.

### How a purchase reaches the account

1. `GET /v1/billing/apple/status` gives the app the product ids and
   `app_account_token`, which is the user's id (a UUID).
2. The app buys with `appAccountToken` set to that id. StoreKit returns a signed transaction
   (JWS), which the app posts to `POST /v1/billing/apple/transactions`.
3. The server verifies the JWS (below), checks the bundle id, the environment and that the
   product is one of the configured ids, then stores the row (`provider = 'apple'`,
   `provider_subscription_id` = `originalTransactionId`) and runs
   `entitlements.sync_user_entitlement`. The tier becomes `premium` with
   `premium_source = 'apple'`.
4. App Store Server Notifications v2 keep the row current: renewals, auto-renew turned off,
   billing retry and grace period, expiry, refunds and revocations.

**Who owns a subscription.** The owner is the account already linked to the
`originalTransactionId`. If none is linked yet, it's the purchase's `appAccountToken`. If the
purchase has no token (an offer code redeemed in the App Store, for example), it's the
signed-in account that posts it. Anyone else posting it gets a 409. One Apple subscription
unlocks one Astraphe account, and a restore while signed in to a different account doesn't
move it. The exception: Apple keeps the `originalTransactionId` when an Apple ID subscribes
again in the same group. So once the linked account's subscription has lapsed, a new purchase
tagged with another account's token moves the row to that account. The old account's tier
is recomputed, and it loses Premium. A notification for a purchase with no token and no linked account is acknowledged
but not stored. The row is created when the user taps Restore Purchases.

**Statuses.** `active`, `trialing` (introductory free trial), `past_due` (Apple's billing
grace period: keeps Premium, and `current_period_end` is the grace end), `billing_retry` (no
grace period: no Premium), `expired`, `revoked` (refund or Family Sharing removal). The
notification's `data.status` wins; without it the status comes from the transaction's dates.

**Prices.** `amount_cents` is the regular renewal price. It comes from the renewal info's
`renewalPrice`, or from the transaction's `price` when it wasn't bought with an offer. A
free-trial transaction reports a price of 0, so that price is never stored.

**Order and duplicates.** Each notification is claimed in `billing_events` as
`apple:<notificationUUID>`. A repeat delivery is answered 200 with `duplicate: true`. If
processing fails, the claim is released and the route returns 500, so Apple retries. Every
write stores the payload's `signedDate` as `synced_at`, and a payload older than what's
stored is skipped, so a late or retried notification can't bring back an old status.

**Lost notifications.** A paid Apple row whose period ended more than
`APPLE_IAP_EXPIRY_GRACE_HOURS` (48) ago with nothing newer is marked `expired` by an hourly
sweep, and the tier drops. The sweep doesn't change `synced_at`, so a renewal that arrives
later still applies. The app also re-sends the Apple ID's current subscriptions whenever
`/upgrade` opens.

### Signature verification

Every transaction, renewal info and notification is a compact JWS (ES256) with an `x5c`
chain. `apple_jws.verify_jws` does what Apple's App Store Server Library does, without the
optional OCSP check:

- the chain has exactly three certificates and the last is byte-for-byte the bundled
  **Apple Root CA - G3**, whose SHA-256 fingerprint is checked when it's loaded;
- the intermediate is signed by the root, is a CA and has Apple's WWDR marker OID
  `1.2.840.113635.100.6.2.1`;
- the leaf is signed by the intermediate and has the App Store signing OID
  `1.2.840.113635.100.6.11.1`;
- every certificate is valid at the payload's `signedDate`;
- the ES256 signature over `header.payload` verifies with the leaf's P-256 key.

On top of that, the bundle id must equal `APPLE_IAP_BUNDLE_ID`. The environment must be
`Production`, or `Sandbox` while `APPLE_IAP_ALLOW_SANDBOX` is on. Xcode's local StoreKit
testing is always refused. For production notifications, `appAppleId` must equal
`APPLE_IAP_APP_APPLE_ID` when that's set. A notification that is signed by Apple but fails
these checks gets a 200 and a warning in the log, and nothing is stored, because Apple would
otherwise retry it for days. A bad signature gets a 400. Tests sign their fixtures with a throwaway test CA
(`backend/tests/test_billing_apple.py`).

**Sandbox.** App Review and TestFlight buy in the sandbox even when the app talks to the
production server, so `APPLE_IAP_ALLOW_SANDBOX` defaults to on, and Sandbox purchases are
stored like real ones (with `environment = 'Sandbox'`, so you can list or remove them) so
the purchase flow works for review. But nobody paid for them, and any TestFlight tester
can buy one for free, so:

- A Sandbox subscription grants Premium **only** to the Astraphe AI user ids in
  `APPLE_IAP_SANDBOX_USER_IDS` (comma-separated UUIDs, default empty). Put the **App Review
  demo account** and the **internal testers** there. For anyone else the row is stored,
  `/v1/billing/apple/status` shows it, and the tier doesn't change. Removing an id takes
  effect at that account's next subscription sync.
- A Sandbox subscription never takes a founding spot and never sets `founding_paid_at`,
  even for a listed account (`founding.py`).
- Stripe test-mode rows follow the same rules with `STRIPE_TEST_USER_IDS`
  ([Stripe test mode](#stripe-test-mode-staging)); live Stripe rows are unaffected.

The demo account usually has admin-granted Premium already (no `premium_source`), which
billing never removes, so it keeps Premium whether or not it's listed. List it anyway, so a
reviewer who buys in the sandbox sees the same result as a real purchase.

### App Store Connect setup

1. **Agreements**: accept the Paid Apps agreement and fill in banking and tax. Enroll in the
   **App Store Small Business Program** (15% commission).
2. **Subscription group**: create one group, "Astraphe Premium", with the auto-renewable
   subscriptions `com.astraphe.premium.monthly` (1 month, $10.99),
   `com.astraphe.premium.annual` (1 year, $89.99) and, optionally,
   `com.astraphe.premium.founding` (1 year, $67.99), priced above the web to cover Apple's fee. Put their ids in
   `APPLE_IAP_PRODUCT_MONTHLY`, `APPLE_IAP_PRODUCT_ANNUAL` and `APPLE_IAP_PRODUCT_FOUNDING`
   (founding rules: [Founding-member plan](#founding-member-plan)). Give each a display name, a description and a review
   screenshot of the purchase screen. Availability: **United States only**, which matches the
   US-only Terms. Pick the prices. Apple adds US sales tax itself.
3. **Introductory offer**: none by default, because every account already gets the no-card
   14-day trial. If you add a free-trial offer, also add its length and the price after the
   trial to `appleRenewalTerms` in `mobile/src/lib/utils/appleBilling.ts`, because Guideline
   3.1.2 and CA B&P 17602 need them next to the button.
4. **App Store Server Notifications**: App Information → App Store Server Notifications. Set
   both the **Production** and the **Sandbox** URL to
   `https://<api host>/v1/billing/apple/notifications`, **Version 2**. Then use "Request a
   Test Notification" (App Store Server API), or check the server log for a `TEST`
   notification.
5. **Server settings**: set `APPLE_IAP_BUNDLE_ID` to the app's bundle id
   (`com.astraphe.coach`) and `APPLE_IAP_APP_APPLE_ID` to the numeric Apple ID from App
   Information.
6. **No shared secret and no API key are needed.** StoreKit 2 transactions and v2
   notifications are self-signed JWS checked against Apple's root certificate. The
   app-specific shared secret is only for the old `verifyReceipt` endpoint, which isn't used.
   An App Store Server API key (.p8) is only needed if you later want to look up history or
   send consumption data. Nothing here uses it.
7. **Xcode**: add the *In-App Purchase* capability to the App target. It has no entitlement
   key. Then run `npx cap sync ios` and build on a Mac.
8. **EULA and privacy**: set the custom EULA to the Terms of Service. Put the Terms and
   Privacy links in the App Store description too (Guideline 3.1.2).

### What the app shows (Guideline 3.1.2, auto-renewal laws)

| Requirement | Where |
| --- | --- |
| Title, length and price of the subscription next to the button (3.1.2; CA B&P 17602, NY GBL 527-a, ROSCA) | `AppleSubscribe.svelte`, using StoreKit's localized `priceString` |
| Renews automatically unless turned off 24 hours before the period ends; charged to the Apple ID | `appleRenewalTerms` |
| How to cancel: Settings › [your name] › Subscriptions; "Manage in the App Store" opens Apple's sheet | `appleRenewalTerms`, `/upgrade` subscription card |
| Links to the Terms of Use (EULA), Privacy Policy and Subscription Terms (3.1.2) | `AppleSubscribe.svelte` |
| Separate unticked consent box (CA B&P 17602) | `AppleSubscribe.svelte`. After a purchase, the app sends `consent` with the terms version, and the server stores `consent_at` and the version on that subscription row, even if Apple's notification created the row first. A restore never sends consent |
| Restore Purchases (3.1.1) | `AppleSubscribe.svelte` |
| Acknowledgment, receipts, renewal and price-increase notices, one-click cancellation | **Apple**, as merchant of record. Astraphe sends no billing email for Apple subscriptions |
| Deleting the account doesn't cancel the App Store subscription, with a link to manage it | `profile/delete-account/+page.svelte` |

**"Subscribe on the web" link (US storefront only).** Since the *Epic v. Apple* injunction,
App Review Guidelines 3.1.1(a) and 3.1.3 let apps on the **United States** storefront link
to a web purchase without an entitlement. The app shows the link only when all of these hold:

- StoreKit's `Storefront.current` is `USA`;
- web billing (Stripe) is configured;
- `APPLE_IAP_WEB_LINK_ENABLED` is on (the default). The link goes to
  `APPLE_IAP_WEB_SUBSCRIBE_URL`.

The link text says the web is cheaper ("Save on the web — from $9.99/month", using the web
monthly price from `/v1/billing/status`; otherwise "Subscribe on the web for a lower
price"), since App Store prices are higher to cover Apple's fee. The link always sits next to the in-app purchase, never in place of it. It opens the web
page, and Stripe Checkout never opens inside the app. If Apple's US rules change, set
`APPLE_IAP_WEB_LINK_ENABLED=false`, and the link disappears without a new build.

**One subscription at a time.** Web checkout refuses an account that is already Premium,
including through Apple. The iOS purchase button is hidden while the account is Premium or
has an active subscription. If someone still ends up with both, Premium stays on while
either is active, and each is cancelled where it was bought.

**Account deletion.** Apple subscriptions can't be cancelled or refunded by Astraphe. The
delete-account screen says so and links to `https://apps.apple.com/account/subscriptions`.
The account's `subscriptions` rows are deleted with it (cascade). Later notifications for
that purchase find no account and are acknowledged without storing anything.

**Data export.** `recipients.json` lists Apple (App Store) when the account has an Apple
subscription (`backend/app/services/account_export.py`).

