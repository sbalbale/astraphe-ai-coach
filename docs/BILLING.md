# Web billing (Stripe)

Premium can be bought on the web through Stripe. Billing is **off** unless the server has
`STRIPE_SECRET_KEY`, `STRIPE_WEBHOOK_SECRET` and at least one of `STRIPE_PRICE_MONTHLY` /
`STRIPE_PRICE_ANNUAL`. With billing off, `/v1/billing/status` returns `{"enabled": false}`,
every other billing route returns 404, no reminder loop runs, and `/upgrade` keeps the
no-card 14-day trial and "Request Premium" flow.

The iOS app never shows Stripe Checkout. It sells Premium through Apple in-app purchase
instead; see [Apple in-app purchase (iOS)](#apple-in-app-purchase-ios).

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

## Apple in-app purchase (iOS)

The iOS app sells the same Premium through StoreKit 2 auto-renewable subscriptions. It is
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
production server, so `APPLE_IAP_ALLOW_SANDBOX` defaults to on. Sandbox rows have
`environment = 'Sandbox'`, so you can list or remove them.

### App Store Connect setup

1. **Agreements**: accept the Paid Apps agreement and fill in banking and tax. Enroll in the
   **App Store Small Business Program** (15% commission).
2. **Subscription group**: create one group, "Astraphe Premium", with two auto-renewable
   subscriptions, for example `com.astraphe.premium.monthly` (1 month) and
   `com.astraphe.premium.annual` (1 year). Put their ids in `APPLE_IAP_PRODUCT_MONTHLY` and
   `APPLE_IAP_PRODUCT_ANNUAL`. Give each a display name, a description and a review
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

The link always sits next to the in-app purchase, never in place of it. It opens the web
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

