# Testing payments without spending money

**Rule: never test payments with live keys or a real App Store purchase.** Every path
below except the last two is free. Use a live-money test only if the owner has first been
told the exact non-refundable cost and has accepted it in writing. Agents follow the same
rule ([AGENTS.md](../AGENTS.md), "Payments").

## What each test path costs

| Path | Money | What it tests | Premium on the real account? |
|---|---|---|---|
| **TestFlight purchase** (iOS) | Free. The App Store sandbox; the sheet says it's for testing and that you won't be charged | The whole iOS flow against the production API: StoreKit sheet, `/v1/billing/apple/*`, App Store Server Notifications | Only if the account's user id is in `APPLE_IAP_SANDBOX_USER_IDS` |
| **App Review** | Free (sandbox) | Same as TestFlight, done by Apple on the demo account | Same allowlist ([APP_STORE.md](APP_STORE.md), section 7) |
| **Apple Sandbox Tester account** (App Store Connect → Users and Access → Sandbox) | Free | Sandbox purchases on a device with a debug or TestFlight build; lets you set the renewal rate and clear purchase history | Same allowlist |
| **Xcode StoreKit testing** (local `.storekit` file) | Free, offline | The purchase UI only. The server refuses Xcode-signed transactions ([BILLING.md](BILLING.md), "Signature verification") | Never |
| **Stripe test mode / Stripe Sandbox on the staging stack** | Free. Test cards such as `4242 4242 4242 4242`; no card is charged | Web Checkout, the Customer Portal, webhooks, renewals, refunds, disputes, emails (off on staging) | Only if the user id is in `STRIPE_TEST_USER_IDS` |
| **Stripe test mode on a local backend** (`stripe listen`) | Free | The same, on your machine, against a local database | Local database only |
| **Stripe LIVE mode** (production keys, a real card) | **Real money. Not free even if you refund it** (below) | Nothing the test paths don't | Yes |
| **A real App Store purchase** (App Store build, real Apple ID) | **Real money.** Refunds go through Apple and aren't guaranteed | Nothing TestFlight doesn't | Yes |

### What a live Stripe test really costs

- **Refunds don't return Stripe's fee.** Stripe keeps the processing fee on a refunded
  card payment. The standard US card fee is 2.9% + 30¢, so a $9.99 monthly charge
  costs about $0.59 even when fully refunded, and a $79.99 annual charge about $2.62.
- **Managed Payments costs more.** Production has Managed Payments on (Stripe is the
  merchant of record), which adds its own percentage fee on top of processing. Check the
  current rate on Stripe's pricing page before you quote a cost.
- **A first live charge can leave a negative balance.** A refund is paid from the Stripe
  balance. Before the charge has settled (a new account takes several days), there's
  nothing to pay it from, so the balance goes negative until the charge settles, and Stripe
  may debit the bank account on file.
- **Payouts need a bank account.** Live charges on an account with no payout bank account
  just accumulate.
- A dispute (chargeback) on a test purchase adds Stripe's dispute fee.

State those numbers before suggesting a live test, and get an explicit "yes, spend it".

## Apple: test an iOS purchase in the sandbox (free)

1. Find the Astraphe AI user id of the account you'll test with (Supabase Studio →
   Authentication → Users, or `select id from auth.users where email = '...'`).
2. Add it to `APPLE_IAP_SANDBOX_USER_IDS` (comma-separated) in the `astraphe-env` Secret and
   restart the API (`kubectl -n astraphe rollout restart deploy/astraphe-api`). Skip this if
   you only want to see the flow work without getting Premium.
3. Install the build from TestFlight and sign in to the app with that account.
4. Profile → Subscription → pick a plan. The sheet is the sandbox one ("for testing
   purposes only"); confirm with any Apple ID. On a debug build, use a Sandbox Tester
   account (Settings → App Store → Sandbox Account).
5. The app calls `/v1/billing/apple/verify`; the row is stored with
   `environment = 'Sandbox'`. Listed accounts become Premium; others stay as they were.
6. Renewals are accelerated (TestFlight renews roughly daily; a Sandbox Tester's rate is
   set in App Store Connect) and stop on their own after a few renewals. The production
   API's expiry sweep then ends Premium.

Sandbox purchases never take a founding spot and never set `founding_paid_at`.

## Stripe: test web checkout on staging (free)

The staging stack is the production API image, running as a second Deployment
(`astraphe-api-staging`, [infrastructure/staging](../infrastructure/staging)) with a Stripe
**test-mode** key, plus the web app built against it on a separate Firebase Hosting site.
It shares the production database and accounts. That's safe because of these guards:

| Risk | Guard |
|---|---|
| A test checkout gives a real user free Premium | Test-mode rows are stored as `environment = 'Sandbox'` and grant Premium only to `STRIPE_TEST_USER_IDS`. A test-mode API also refuses `/checkout` and `/portal` (403) to everyone else and shows them no plans |
| Staging runs with the live key by mistake | `STRIPE_REQUIRE_TEST_MODE=true` in the Deployment: the API refuses to start with anything but `sk_test_` / `rk_test_` |
| A test webhook reaches production, or a live one reaches staging | Each API checks the event's `livemode` against its key and ignores the other mode's events (200, logged as an error) |
| A test subscription counts as a sale | Sandbox rows never take a founding spot, get no reminders from the live API, and are never sent to the live key (portal, account deletion) |
| Staging runs jobs or messages real users a second time | The Deployment sets `BACKGROUND_LOOPS_ENABLED=false` (no loop or startup job), `PUSH_DELIVERY_ENABLED=false` and `EMAIL_DELIVERY=off`, in `env`, where no Secret can override them |
| Deleting an account on staging leaves a live subscription billing | A test-mode API refuses to delete an account that has any live Stripe subscription (409) |

Staging has no Redis (`REDIS_URL=""`), so rate limits are per pod and WHOOP/Strava OAuth
connects fail closed there. Don't connect providers on staging. It also can't clear the
production API's cached account settings, so after a test purchase on staging the
production apps may show the old tier for up to a minute (`USER_CONFIG_CACHE_TTL_SEC`).

### Steps

1. Add the test account's user id to `STRIPE_TEST_USER_IDS` in `astraphe-env` (both APIs
   read it, so they agree), then restart both Deployments.
2. Open the staging web app (`https://<staging-site>.web.app`) and sign in with the
   test account. The Upgrade page shows the plans; other accounts see none.
3. Check out with a test card, any future expiry, any CVC and a **US** billing address
   (a non-US address is cancelled and refunded, as in production):

   | Card | Result |
   |---|---|
   | `4242 4242 4242 4242` | Succeeds |
   | `4000 0025 0000 3155` | Asks for 3D Secure authentication |
   | `4000 0000 0000 0002` | Declined |
   | `4000 0000 0000 0341` | Saved, but the charge fails (use it with a trial to test a failed first charge) |

4. The webhook stores the subscription as `environment = 'Sandbox'` and the account
   becomes Premium. Staging sends no email, so check the result in the app and in the Stripe
   Dashboard (test mode) → Subscriptions.
5. To test renewals, trials ending or failed payments without waiting, use a Stripe
   [test clock](https://docs.stripe.com/billing/testing/test-clocks) in the test Dashboard.
6. Refunds and disputes: refund the test payment in the test Dashboard (Premium ends), or
   pay with a dispute test card from Stripe's testing docs.

### Local alternative (no staging needed)

Run the backend locally against the local Supabase with a test key in `backend/.env`, and
forward webhooks with the Stripe CLI:

```sh
stripe listen --forward-to localhost:8000/v1/billing/stripe/webhook   # prints a whsec_ for STRIPE_WEBHOOK_SECRET
```

### Staging web app

The web app is deployed by hand to its own Firebase Hosting site in the same project, never
by CI and never as a per-PR preview channel (those are disabled on purpose). Production's
`firebase.json` and workflow are unchanged.

```sh
cd mobile
VITE_API_URL=https://<staging-api-host> \
VITE_SUPABASE_URL=<production Supabase URL> VITE_SUPABASE_KEY=<production anon key> \
pnpm build
# Deploy with the same script CI uses; the extra origin goes into the CSP header's
# connect-src (the build's <meta> CSP already has it). Refused for the production site.
FIREBASE_PROJECT=astrapheai FIREBASE_SITE=<staging-site-id> \
FIREBASE_CSP_CONNECT_SRC_EXTRA=https://<staging-api-host> \
FIREBASE_ACCESS_TOKEN="$(gcloud auth print-access-token)" \
node scripts/deploy-firebase-hosting-rest.mjs
```

The staging API allows the site's origin through `CORS_EXTRA_ORIGINS`. Sign in with email
and password there: links in auth emails go to the production site.

### Turning staging on (once)

1. **Stripe**: in a Stripe Sandbox (or test mode), create the product and monthly /
   annual prices like production ([BILLING.md](BILLING.md), "Stripe dashboard setup"), a
   restricted key with the same permissions as the live one, and a webhook endpoint at
   `https://<staging-api-host>/v1/billing/stripe/webhook` with the same API version and
   events. Copy its signing secret. If Checkout rejects Managed Payments in the sandbox,
   set `STRIPE_MANAGED_PAYMENTS=false` for staging.
2. **Secret**: fill in a local copy of
   [`astraphe-staging-env.secret.example.yaml`](../infrastructure/staging/astraphe-staging-env.secret.example.yaml)
   and apply it. Never commit it.
3. **Image**: set `newTag` in `infrastructure/staging/kustomization.yaml` (a local edit,
   not committed) to the commit sha production runs
   (`kubectl -n astraphe get deploy astraphe-api -o jsonpath='{..image}'`). The placeholder
   tag doesn't exist, so forgetting this fails safe (the pod can't pull an image).
4. **Apply**: `kubectl apply -k infrastructure/staging`, then check the log for
   `Stripe billing in TEST mode` and `BACKGROUND_LOOPS_ENABLED=false`.
5. **Hostname**: add a Cloudflare tunnel public hostname for the staging API, pointing at
   `http://astraphe-api-staging.astraphe.svc.cluster.local:8000`. If the production
   hostname gets the edge header (`CLOUDFLARE_EDGE_SECRET`), give the staging one the same
   rule, or its requests are refused.
6. **Web**: create the Firebase Hosting site, then build and deploy it as above.

To turn staging off: `kubectl delete -k infrastructure/staging`, delete the Secret, and
disable the test webhook endpoint.

## Allowlists

| Setting | Where | Grants Premium from |
|---|---|---|
| `APPLE_IAP_SANDBOX_USER_IDS` | `astraphe-env` | App Store Sandbox purchases (TestFlight, App Review, Sandbox Testers) |
| `STRIPE_TEST_USER_IDS` | `astraphe-env` (shared by production and staging) | Stripe test-mode subscriptions |

Both are comma-separated Astraphe AI user ids (UUIDs, case-insensitive). To add or remove
one, edit the Secret and restart the Deployments that read it. A removal takes effect at
that account's next subscription sync; to end a test Premium now, cancel the test
subscription (Stripe test Dashboard, or the sandbox account's subscription settings on iOS).

## Cleaning up test accounts

- **Stripe**: cancel the test subscriptions in the test Dashboard (the webhook ends
  Premium), then delete the test data or the whole Sandbox.
- **Apple**: sandbox subscriptions stop renewing on their own; clear a Sandbox Tester's
  purchase history in App Store Connect to buy again.
- **Database**: test rows can be listed and removed any time:

  ```sql
  select user_id, provider, status, plan from public.subscriptions where environment = 'Sandbox';
  -- Stripe test rows only; drop the provider filter to remove Apple sandbox rows too.
  delete from public.subscriptions
   where environment = 'Sandbox' and provider = 'stripe' and user_id = '<uuid>';
  ```

  Deleting a row doesn't change the tier by itself. Cancel first, or reset the account's tier
  in the admin tools.
- Take the account off the allowlists when it's no longer a test account.
