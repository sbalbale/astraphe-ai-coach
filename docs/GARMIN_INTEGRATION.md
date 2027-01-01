# Garmin Integration

Garmin's developer documents (API specs, the Start Guide, the program agreement) are
confidential. This repo is public, so this page only describes what our code does and what
you need to run it. For payload fields, limits, token lifetimes and anything else defined by
Garmin, see the Garmin developer docs (private, developerportal.garmin.com).

## Current Status

ASTRAPHE connects Garmin in one of two ways:

1. **Official Garmin Connect Developer Program** (the hosted service). OAuth 2.0 with PKCE.
   Garmin **pushes** new data to our webhooks; nothing pulls history. Users can import past
   workouts from a Garmin data-export file instead (Connected apps → Import history). Code:
   [`services/garmin_official.py`](../backend/app/services/garmin_official.py) for auth and
   lifecycle, the routes in [`routers/garmin_sync.py`](../backend/app/routers/garmin_sync.py),
   and [`services/garmin_official_ingest.py`](../backend/app/services/garmin_official_ingest.py)
   for the data pushes.
2. **Unofficial username/password login**, using the community
   [`python-garminconnect`](https://github.com/cyberjunky/python-garminconnect) library
   ([`services/garmin.py`](../backend/app/services/garmin.py)). It is **off by default**
   (`GARMIN_CREDENTIAL_LOGIN_ENABLED=false`) and meant only for self-hosters running their own
   instance. It is not affiliated with or endorsed by Garmin, it may break at any time, and it
   may violate Garmin's terms. When it's enabled, the app shows that warning above the sign-in
   form. With the flag off, its routes return 404, its poll loop doesn't start, and the app
   never mentions it.

**Production guard.** With `APP_ENV=production` and the official credentials set
(`GARMIN_CONSUMER_KEY` / `GARMIN_CONSUMER_SECRET`), the server refuses to start if
`GARMIN_CREDENTIAL_LOGIN_ENABLED` is true (`garmin_credential_login_conflict` in `main.py`).

Garmin migrated the Connect Developer Program from OAuth 1.0a to OAuth 2.0 PKCE. The old
OAuth 1.0a settings (`GARMIN_OAUTH_CONFIRM_URL`) have been removed.

## Configuration

Backend settings (`backend/app/config.py`, example values in `backend/.env.example`):

```env
# Official program (OAuth2 PKCE). Garmin's portal calls the client id/secret the
# "consumer key"/"consumer secret". Leave unset to hide the official connect button.
GARMIN_CONSUMER_KEY=
GARMIN_CONSUMER_SECRET=
# Secret last path segment of the data webhook URL registered in the portal.
# python -c "import secrets; print(secrets.token_urlsafe(32))"
GARMIN_WEBHOOK_PATH_TOKEN=
# Secret last path segment of the lifecycle webhook URLs (a different random value).
GARMIN_LIFECYCLE_PATH_TOKEN=
# Legacy: the lifecycle path token before GARMIN_LIFECYCLE_PATH_TOKEN existed. Only used
# while that is unset (production warns at startup). No longer signs anything.
GARMIN_WEBHOOK_SECRET=
GARMIN_OAUTH2_AUTHORIZE_URL=https://connect.garmin.com/oauth2Confirm
GARMIN_OAUTH2_TOKEN_URL=https://diauth.garmin.com/di-oauth2-service/oauth/token
# Host only. The code appends the path: /wellness-api/rest/... for ping callbacks and
# backfill, /partner-gateway/rest/user/... for user id, permissions and registration.
GARMIN_API_BASE=https://apis.garmin.com
GARMIN_CALLBACK_HOSTS=apis.garmin.com
GARMIN_WEBHOOK_MAX_BODY_BYTES=16777216
# Per-IP requests per minute for the Garmin webhook routes (own bucket, see below).
GARMIN_WEBHOOK_RATE_LIMIT_RPM=1200
GARMIN_BACKFILL_ENABLED=false

# Unofficial password login + poll loop (self-hosters only; must stay false in production
# when the official credentials are set)
GARMIN_CREDENTIAL_LOGIN_ENABLED=false
GARMIN_SYNC_POLL_HOURS=1
GARMIN_SYNC_POLL_MINUTES=

# Fernet key encrypting oauth_tokens.access_token/refresh_token for every
# provider; required in production. See app/services/token_crypto.py.
OAUTH_TOKEN_ENCRYPTION_KEY=
```

Garmin developer portal setup:

- **Redirect URI:** `{APP_BASE_URL}/v1/sync/oauth/garmin/callback`
- **Data endpoints (every summary type):** `{APP_BASE_URL}/v1/sync/garmin/webhook/{GARMIN_WEBHOOK_PATH_TOKEN}`
- **Deregistration endpoint:** `{APP_BASE_URL}/v1/sync/garmin/webhook/deregistrations/{GARMIN_LIFECYCLE_PATH_TOKEN}`
- **User Permissions Change endpoint:** `{APP_BASE_URL}/v1/sync/garmin/webhook/user-permissions/{GARMIN_LIFECYCLE_PATH_TOKEN}`

The secret path segments are redacted from access logs (`SECRET_PATH_MARKERS` in
`app/core/log_config.py`). They still appear in the portal and in any proxy or CDN logs, so
treat them like credentials and rotate them if those leak.

**Switching the lifecycle token.** To move an existing deployment off the legacy
`GARMIN_WEBHOOK_SECRET` path segment: generate a token, **update both lifecycle URLs in the
Garmin developer portal** to end in it and set `GARMIN_LIFECYCLE_PATH_TOKEN` at about the same
time (deploy right after saving the portal change). Until both are done, Garmin's lifecycle
notifications get 404s; Garmin retries them, but check the portal's delivery log afterwards.

**Rate limiting.** Many users' notifications arrive from a few Garmin IPs, so the Garmin
webhook routes skip the general per-IP limit and use their own bucket
(`garmin_webhook:{ip}`, `GARMIN_WEBHOOK_RATE_LIMIT_RPM` per minute, `main.py`).

## Official Connect Flow (OAuth 2.0 PKCE)

This follows Garmin's OAuth 2.0 PKCE specification (Garmin developer docs, private).

1. **Consent in the app.** On Profile → Connected apps → Garmin → Connect, the app lists the
   Garmin data ASTRAPHE may receive (activities with GPS/location, all-day heart rate, sleep,
   HRV, stress, SpO2, respiration, skin temperature, VO2 max and fitness metrics, body
   composition). It explains that ASTRAPHE's self-hosted AI coach analyses the data and that AI
   output isn't medical advice, links `LEGAL_URLS.aiTransparency`
   (`mobile/src/lib/legalLinks.ts`), and says that disconnecting deletes the data received from
   Garmin. The user must tick the consent box before "Continue to Garmin". The text lives in
   `mobile/src/lib/utils/garminConnect.ts`; bump `garmin_official.CONSENT_VERSION` (now
   `2027-01-01`) when it changes materially.
2. **`GET /v1/sync/oauth/garmin/authorize?consent=true&json_url=true[&web_return=]`**
   (signed in). Refused without `consent=true` (400) and when Garmin isn't configured (503).
   It makes a signed, single-use `state` (`app/services/oauth_state.py`) and a PKCE verifier
   with an S256 challenge, stores the verifier and the consent time Fernet-encrypted in Redis
   (`garmin_pkce:{state nonce}`; production refuses without Redis), and returns Garmin's
   authorize URL.
3. **`GET /v1/sync/oauth/garmin/callback?code&state`.** Verifies and burns the state, exchanges
   the code at `GARMIN_OAUTH2_TOKEN_URL`, then reads the Garmin user id and permissions from
   `{GARMIN_API_BASE}/partner-gateway/rest/user/id` and `.../user/permissions`. Like WHOOP and
   Strava, it **links nothing here**: the tokens are parked under a one-time result code and the
   browser returns to the app with `?provider=garmin&result=<code>` (web return, or the
   `astraphe://connected` deep link through the landing page). A failure (user cancelled,
   state expired, exchange failed) returns the same way with `error=cancelled|expired|failed`
   instead of `result`; when the state can't be verified at all, the callback shows an HTML
   page with a link back into the app. WHOOP's callback does the same.
4. **`POST /v1/sync/oauth/garmin/complete {result}`** (signed in, health-data consent
   required: 403 otherwise). Links only if the caller started the flow (403 otherwise). It
   upserts `oauth_tokens` (`provider='garmin'`, `auth_method='oauth2'`, `external_user_id` =
   Garmin user id, encrypted tokens and expiries, `granted_permissions`, `consented_at`,
   `consent_version`). The upsert replaces an existing password-login row for the athlete, which
   is how "Reconnect with Garmin" works. A Garmin account already linked to another ASTRAPHE
   account returns 409. Nothing is backfilled.

The app finishes step 4 from the connections page. On a cold start (the app was closed while
the user was on Garmin's page) the root layout's `appUrlOpen` handler routes
`astraphe://connected?...` to `/profile/connections?provider=..&result=..` (or `&error=..`), so
the link still completes.

**Tokens.** Refresh tokens rotate on every refresh, so the stored one is always replaced.
The `token_refresh` loop refreshes official Garmin tokens shortly before they expire, under
the same atomic `refresh_lock_expires_at` claim WHOOP uses, so two replicas never spend one
refresh token. The push ingest gets its bearer token through
`garmin_official.get_valid_access_token`, which refreshes an expired token first. Lifetimes:
see the Garmin developer docs (private). If Garmin rejects a refresh token, the refresh sweep
may treat the connection as revoked (see below).

**Connection status.** `GET /v1/sync/garmin/connection` returns `{official_available,
credential_login_enabled, consent_version, connected, auth_method, permissions, device_model,
needs_reconnect, last_push_at}` and no secrets. `GET /v1/sync/status` has
`integrations.garmin = {connected, needs_reconnect, auth_method, last_sync}` (`last_sync` is
`last_push_at` for official links, `last_synced_on` for password-login links).

- `last_push_at` (`oauth_tokens.last_push_at`) is stamped by
  `garmin_official.mark_push_received` each time a push or ping for the user is processed. The
  app shows it as "Last data from Garmin: …" on the Garmin row.
- `needs_reconnect` is true for a password-login row while `GARMIN_CREDENTIAL_LOGIN_ENABLED` is
  false: nothing syncs through it any more. The app doesn't show it as connected; the Garmin
  row offers **Reconnect with Garmin**, which runs the official consent flow above.

## Disconnect, Deregistration and Permission Changes

| Event | What happens |
|---|---|
| In-app **Disconnect** (`DELETE /v1/sync/garmin`, official) | Garmin's DELETE registration (`partner-gateway/rest/user/registration`; required for an in-app disconnect), then delete the tokens and **purge the data received through the official API**. The response carries `purged` and `kept_history` (password-login history was kept) |
| **Account deletion** (`DELETE /v1/athlete`) | `revoke_provider_grants` also calls Garmin's DELETE registration; the rows go with the account (cascade) |
| Garmin **Deregistration** notification (user removed ASTRAPHE in Garmin Connect) | Tokens deleted, official-API data purged (Garmin isn't called back) |
| Garmin **User Permissions Change** | Permissions re-read from Garmin (the notification's list is the fallback) and stored. If `ACTIVITY_EXPORT` was withdrawn, official-API workouts are purged; if `HEALTH_EXPORT` was withdrawn, official-API health data is purged. If no export permission is left, the full disconnect runs |
| Refresh token rejected (`invalid_grant`) | Only the `token_refresh` sweep acts on it. The first rejection is stamped (`revoked_seen_at`); a rejected row is then disconnected like a deregistration, unless more than 3 rows are rejected in the sweep (new, waiting and day-old rejections counted together): then nobody is disconnected and a CRITICAL alert is logged every sweep until someone looks. Elsewhere a rejection isn't acted on: the push ingest still stores push entries (pings and files are retried), and a permission change falls back to the notification's list |
| Unofficial session **Disconnect** | Stored session deleted; imported data stays |

**What the purge deletes.** Every table Garmin data lands in (`workouts`, `biometrics`,
`sleep_periods`, `sleep_stage_segments`, `heart_rate_series`, `weigh_ins`) has a
`via_garmin_api` flag (migration `20270101200000_garmin_official_cutover.sql`). The official
ingest sets it on every `source='garmin'` row it writes or updates. The purge
(`garmin_official.purge_garmin_data`) deletes flagged rows (workouts with their stream blobs),
plus, as a safety net, `source='garmin'` rows created after `oauth_tokens.consented_at`. In
`biometrics` it clears the Garmin fields (`metric_sources` entries of `garmin`) of flagged rows
and deletes a row when nothing else is left. Rows from the earlier password login that the
official API never touched are **kept**; that is what `kept_history` reports. Afterwards it
recomputes the PMC and daily strain and drops caches. Derived scores on mixed-source days are
not recomputed until the next reprocess.

**Order and retries** (`garmin_official.disconnect`):

1. Deregister at Garmin. Only 2xx or 404 count as confirmed. A 401/403 triggers one token
   refresh and a retry; a rejected refresh token means the grant is already gone. If Garmin
   doesn't confirm, **nothing changes**: an in-app disconnect returns 502 asking the user to
   retry or remove ASTRAPHE in Garmin Connect. Once confirmed, the stored tokens are blanked.
2. Purge.
3. Delete the token row last. A failed purge leaves the row in place, so a retry finds it.

Token refreshes re-read the row after taking the refresh lock, so a refresh token another
replica already rotated is never spent (Garmin would reject it and it would look like a
revoked grant). A connect whose permissions read failed stores `granted_permissions = NULL`
(unknown), not an empty list.

**Lifecycle webhooks.** Requests without the right path token (`GARMIN_LIFECYCLE_PATH_TOKEN`,
or legacy `GARMIN_WEBHOOK_SECRET` while that is unset) get 404. A valid notification is
written to the durable job table (`garmin_webhook_jobs`, kind `lifecycle`) and answered
**200 at once**; a background task processes it, and `official_jobs_loop` retries the job if
that run fails or the replica restarts. Only if the job can't be stored is the notification
processed inline (500 on failure, so Garmin redelivers). The handlers are idempotent. The
combined data webhook also handles any `deregistrations` / `userPermissionsChange` keys (in
its own job, before the data), as a safety net for a portal that points those at the data
URL. Garmin work has its own table because the previous release deletes any
`account_cleanup_jobs` kind it doesn't know; `garmin_lifecycle` rows an earlier build left
there are still drained by `cleanup_queue`.

## Attribution and AI Transparency

Garmin's brand guidelines require attributing Garmin data.

- `mobile/src/lib/components/GarminAttribution.svelte` shows **"Garmin [device model]"**, or
  just "Garmin" when the model isn't known, on every screen showing Garmin data (today,
  workout list and detail, sleep, recovery, readiness, strain, heart rate, weight, training).
  Workouts use `workouts.device_name` (set from the activity summary); health screens use the
  connection-level `oauth_tokens.device_model` (stored through
  `garmin_official.record_device_model`) from `GET /v1/sync/garmin/connection`. `"unknown"`
  counts as no model.
- Derived scores (recovery, readiness, strain, training load) and the coach views add
  "Insights derived in part from Garmin device-sourced data" when the athlete has a Garmin
  connection or Garmin-sourced data.
- The connections page uses the official Garmin Connect app tile
  (`mobile/static/garmin-connect-tile.png`) for the Garmin row.

## API Routes

Official ([`backend/app/routers/garmin_sync.py`](../backend/app/routers/garmin_sync.py)):

- `GET /v1/sync/garmin/connection`
- `GET /v1/sync/oauth/garmin/authorize?consent=true`
- `GET /v1/sync/oauth/garmin/callback`
- `POST /v1/sync/oauth/garmin/complete`
- `DELETE /v1/sync/garmin` (either auth method)
- `POST /v1/sync/garmin/webhook/deregistrations/{GARMIN_LIFECYCLE_PATH_TOKEN}`
- `POST /v1/sync/garmin/webhook/user-permissions/{GARMIN_LIFECYCLE_PATH_TOKEN}`

`garmin_sync.router` is included **before** `sync.router` (`main.py`), so these routes win over
sync.py's generic `/oauth/{provider}/complete` and `DELETE /{provider}`.

Unofficial (404 unless `GARMIN_CREDENTIAL_LOGIN_ENABLED`):

- `POST /v1/sync/garmin/connect`: body `{ username, password, days? }`. Returns
  `{ status: "success", ... }` or `{ mfa_required: true, state_token }`. Limited to 5
  attempts per hour.
- `POST /v1/sync/garmin/connect/mfa`: body `{ state_token, mfa_code, days? }`. Limited to
  10 attempts per hour.
- `POST /v1/sync/garmin/backfill?days=90`: manual re-sync (1–365 days, 3 per hour).

Failures of the unofficial login are logged with the exception **type only**, because
garminconnect messages can echo the username.

Shared ([`backend/app/routers/sync.py`](../backend/app/routers/sync.py)):

- `GET /v1/sync/status` (`integrations.garmin`, see above).
- `POST /v1/sync/garmin/webhook/{GARMIN_WEBHOOK_PATH_TOKEN}` receives official data pushes.
- `POST /v1/sync/refresh-strain`

## Official API Data Ingestion

`services/garmin_official_ingest.py` turns Garmin notifications into data. Garmin sends data
as the user syncs a device (push or ping); older history comes from a user-uploaded Garmin
export (history import), not from the API.

**Endpoint.** Every summary type points at the same URL because the body is keyed by summary
type. There is one data route, `POST /v1/sync/garmin/webhook/{GARMIN_WEBHOOK_PATH_TOKEN}`:
Garmin doesn't sign notifications, so the registered URL carries a long random secret. 404 for
a wrong token or when unset. When Garmin's `garmin-client-id` header is present it must equal
`GARMIN_CONSUMER_KEY` (401 otherwise); it isn't a secret, so this is a sanity check on top of
the path token. The old `X-Garmin-Signature` HMAC route (`POST /v1/sync/garmin/webhook`) has
been removed.

After authentication, the handler:

1. caps the body at `GARMIN_WEBHOOK_MAX_BODY_BYTES`, because activity detail pushes carry
   samples inline;
2. drops an exact redelivery of a body already processed in the last 7 days (remembered in
   Redis once its job is done; fails open without Redis because every write is an idempotent
   upsert) or still queued (unique `dedupe_key` on the job);
3. stores the body in `garmin_webhook_jobs` (503 if that fails, so Garmin redelivers), then
   answers 200 and processes it in a background task, so the notification isn't held open
   while callbacks are fetched. A run that fails or dies is retried from the job (only the
   entries that failed), so nothing acknowledged is lost.

Every write re-checks the connection right before it happens
(`garmin_official.still_connected`): the connection generation the notification was read
against must still exist, not be mid-disconnect, and still grant the summary type's
permission (`ACTIVITY_EXPORT` for activities, details and files; `HEALTH_EXPORT` for the
rest). A type the connection doesn't grant is skipped without fetching it. Kept activity
files remember their generation and are dropped after a reconnect; they are checked before
the download and again before the write. Each activity-file download request, retries
included, takes its own slot of the client-wide download budget.

Daily biometrics from several pushes land on one row per day. The save is serialized per
athlete and day across replicas (Redis lock) and written with `merge_biometrics_day`, a
field-level merge: a field the write leaves out keeps its stored value, and only an explicit
null clears one (with its `metric_sources` entry). Partial writers (weigh-ins, day strain)
never send nulls; the full recompute sends one only for a field it read as set and now
computes as empty. So two pushes for the same day can't wipe each other's fields. The
`via_garmin_api` marker is set in the same write as the values.

**Push vs ping.** A push entry carries the summary inline. A ping entry carries a callback URL,
which we fetch with the user's bearer token (from `get_valid_access_token`, refreshed if it
expired). The token is only sent to an https URL on a host in `GARMIN_CALLBACK_HOSTS` (default
`apis.garmin.com`, port 443, no userinfo). Responses are size-capped.

**Mapping.** Source is always `garmin`, so canonical merge, source priority and cross-provider
dedupe treat it the same as the password-login poll, and the mapping helpers in
`services/garmin.py` are reused. Activities (summary, details and FIT files) become `workouts`
(key `garmin_activity_id`), streams and laps, plus `workouts.device_name`; daily summaries feed
resting HR, the all-day `heart_rate_series` (then workout detection and day strain); sleep
summaries feed `biometrics` sleep fields, `sleep_periods` and `sleep_stage_segments`; HRV feeds
`biometrics.hrv_rmssd`; body composition feeds `weigh_ins`; `skinTemp` feeds
`biometrics.skin_temp_deviation_c`; `pulseOx` is a fallback for `biometrics.spo2_pct` on nights
whose sleep summary had none. The field-level mapping is in the code. Summary types nothing reads yet are acknowledged and dropped (`IGNORED_TYPES`). Every
row written gets `via_garmin_api = true`, and each athlete touched gets
`mark_push_received` (→ `last_push_at`).

After a notification, each athlete it touched gets a day-strain refresh for each workout day,
then one TSS recompute and PMC rebuild, then the post-workout debrief, so the coach sees the
scored workout.

**Ordering and failures.** Activity summaries, details and files arrive as separate POSTs in
no guaranteed order. Ingest is serialized per athlete within a process, and a save that fails
(for example a unique-key race with another replica) is retried once. Streams already stored
are kept when a later details push arrives, so the FIT file's streams are never replaced by
coarser samples. Ping callbacks are retried on timeouts, 429 and 5xx; because the 200 has
already been sent, Garmin never redelivers, so a summary entry that still fails is logged (ids
and error class) and lost. Activity files are different: a file whose activity isn't stored
yet, or whose download fails, is kept in a Redis queue (`garmin_official_jobs`) and retried
while Garmin's callback URL is still valid; downloads share a cluster-wide rate limit. A
multisport file gives each leg only its own time slice; a parent's or transition's file is
dropped.

**Privacy.** Logs carry summary types, counts, ids and error class names. They never include
heart rate, sleep, HRV, weight or location values, or tokens.

**Backfill.** `request_backfill(db, athlete_id, summary_type, start, end)` calls
`{GARMIN_API_BASE}/wellness-api/rest/backfill/{summaryType}` with the user's bearer token; Garmin
later delivers the data through the same webhook. It raises `GarminBackfillDisabled` unless
`GARMIN_BACKFILL_ENABLED=true`, and nothing calls it automatically. Whether your program tier
allows backfill, and its limits: see the Garmin developer docs (private).

## Data Model

Garmin contributes to:

- `oauth_tokens` (official): `provider='garmin'`, `auth_method='oauth2'`,
  `external_user_id` = Garmin API user id, `access_token`/`refresh_token` (Fernet),
  `expires_at`, `refresh_expires_at`, `granted_permissions`, `consented_at`,
  `consent_version`, `device_model` (migration `20261231221100_garmin_official_oauth2.sql`),
  `last_push_at` (migration `20270101200000_garmin_official_cutover.sql`).
- `oauth_tokens` (unofficial): `provider='garmin'`, `auth_method='credential'`, `access_token` = the serialized client
  session (`garminconnect`'s own internal token store — see Auth Flow — not
  `garth`, despite that being a common auth dependency for similar libraries;
  this version of `python-garminconnect` doesn't use it), Fernet-encrypted when
  `OAUTH_TOKEN_ENCRYPTION_KEY` is set (plaintext legacy rows still decrypt),
  `external_user_id` = Garmin display name. Every other provider's
  `access_token`/`refresh_token` is encrypted the same way — see
  `app/services/token_crypto.py`.
- `workouts`: canonical activity summary with `source='garmin'`, plus
  `garmin_activity_id` (unique fast-path dedup column, mirrors
  `strava_activity_id`), `elevation_gain_m`, `calories` and `device_name`.
- `via_garmin_api` (boolean, default false) on `workouts`, `biometrics`, `sleep_periods`,
  `sleep_stage_segments`, `heart_rate_series` and `weigh_ins`: true once the row was written or
  updated with data from the official API. The disconnect purge keys on it (see above).
- `activity_streams` / `activity_laps`: FIT-derived streams and laps (same keys as Strava).
- `heart_rate_series`: one row per athlete, day and source with the day's
  all-day heart rate (`source='garmin'`, ranked above WHOOP and HealthKit when
  several exist).
- `workouts` with `source='hr_detected'`: workouts detected from that series
  (see Workout Detection below).
- `weigh_ins`: Garmin weigh-ins (`source='garmin'`). A weigh-in the athlete
  deleted stays deleted on re-sync.
- `biometrics`: sleep / HRV / resting HR / SpO2 / skin temp deviation merged
  per-field via `metric_sources` (a JSONB map of field → winning source) —
  there's no single row-level `source` column. A day where Garmin's HRV value
  wins shows `hrv_source='garmin'`. `spo2_pct` comes from `dailySleepDTO.avgSpO2`
  in the same sleep-summary call already made for sleep/HRV — no extra Garmin
  API request. A `0` (or negative / non-numeric / missing) `avgSpO2` is treated as
  no reading and not stored.
  `skin_temp_deviation_c` comes from the same call's top-level `avgSkinTempDeviationC`
  (a sibling of `dailySleepDTO`, not nested inside it), gated on `skinTempDataExists`
  since the value is stale/untrustworthy during Garmin's ~2-3 week baseline
  calibration window. This is a **deviation from the athlete's own baseline**
  (Garmin Connect's "Avg Skin Temp Change"), not an absolute reading like
  WHOOP's `skin_temp` (`skin_temp_celsius`, ~33-35°C) — so it doesn't merge
  directly with `skin_temp`. Instead, `process_and_save_biometrics` normalizes
  any absolute-reading source into the same signal by subtracting the average
  of that athlete's own `skin_temp` values over the 7 calendar days before the
  reading (today's own stored value and any 0/missing readings are excluded,
  matching the mobile recovery page's `baselineAvg7d`) before it
  reaches the merge step, so both Garmin's native deviation and WHOOP's
  computed one land in `skin_temp_deviation_c` as directly comparable deltas
  from personal baseline (see `docs/DATA_MODELS.md`). No official partner
  Health API access is needed for either field — both come from the same
  community-login `get_sleep_data()` call already in use.

`workouts.source` and `biometrics.hrv_source` have included `'garmin'` since the
initial schema — no migration was needed for those. `garmin_activity_id` and
`calories` were new columns added in
`20260805150000_garmin_activity_id_and_calories.sql`.

## Unofficial Login: Auth Flow

Self-hosters only (see Current Status). The connection is credential-based:

```text
Mobile profile/connections → Connect Garmin
  -> POST /v1/sync/garmin/connect { username, password, days }
  -> backend calls garminconnect login (never stores the password)
  -> if MFA: hold the pending login (in-process + Redis), return { mfa_required, state_token }
       -> POST /v1/sync/garmin/connect/mfa { state_token, mfa_code, days }
  -> persist the encrypted session in oauth_tokens
  -> schedule background backfill
```

`garminconnect` (this version) does not depend on `garth`; login produces its
own small JSON token store (`client.client.dumps()` / `.loads()`) that this
integration encrypts before writing to `oauth_tokens.access_token`.

MFA pending state is held in an in-process dict keyed by `state_token` (5 min
TTL), and its serializable `client_state` (returned by `login()`, rebuilt by
`resume_login(client_state, code)` on any `Garmin` instance, garminconnect >= 0.3.20)
is shared through Redis as `garmin_mfa:{state_token}`, Fernet-encrypted with
`OAUTH_TOKEN_ENCRYPTION_KEY` (it holds session cookies) and taken once (GETDEL). So
the connect and MFA requests may land on different replicas. (Older library
versions kept the state only on the live client, whose `curl_cffi` session can't be
pickled; without Redis, only the replica that started the login can finish it.)

Invalidate a compromised session by changing the Garmin password or signing out
of all devices in Garmin Connect account settings, then Unlink + reconnect in-app.

## Unofficial Login: Sync Flow

```text
Connect / backfill / poll tick
  -> restore persisted session (no username/password on routine sync)
  -> fetch activities by date window
  -> map summary → WorkoutPayload(source="garmin")
  -> process_and_save_workout (canonical merge/dedup)
  -> download ORIGINAL FIT → parse streams/laps → activity_streams / activity_laps
  -> per day: fetch sleep (incl. SpO2, skin temp deviation) / HRV / heart rates
       -> save sleep stage segments and naps
       -> save the all-day heart-rate series, run workout detection,
          refresh the day's strain
       -> process_and_save_biometrics
  -> fetch weigh-ins for the window (one call)
  -> recompute CTL/ATL once if detections changed
```

Polling:

- Started at FastAPI startup (`garmin.poll_loop`, wired in `main.py`), only when
  `GARMIN_CREDENTIAL_LOGIN_ENABLED` is true.
- Cadence: `GARMIN_SYNC_POLL_MINUTES` when set (production uses 15), else
  `GARMIN_SYNC_POLL_HOURS` (default 1). Each tick reuses the stored session, so
  shorter cadences only spend the lighter API rate limit, not the login one.
- Window: recent 2 days (`POLL_WINDOW_DAYS`) of activities + biometrics —
  small on purpose, so a missed tick's Garmin-quota spend stays cheap.
- Multi-replica safe: each tick claims `oauth_tokens.refresh_lock_expires_at`
  per athlete (mirrors WHOOP's proactive-refresh claim pattern) before
  syncing, so only one replica works a given athlete at a time.

## Workout Detection And Day Strain

Garmin's `get_heart_rates` response (already fetched for resting HR) carries
the day's 2-minute heart rate. After saving it, `hr_activity_detection` looks
for unrecorded sessions: at least 10 minutes at or above 40% of heart-rate
reserve, cool spells up to 6 minutes bridged, never within ±5 minutes of a
recorded workout. Activities sync before biometrics, so recorded workouts are
already there to defer to; a recorded workout arriving later replaces an
overlapping detection. Runs where Garmin repeats the same value (sensor lost
contact) are dropped first (`heart_rate_series.drop_flatlines`).

The day's strain is then recomputed: workouts' zone minutes plus all-day
minutes at or above 50% of max HR outside workouts. Today's series grows
through the day, so each poll pass refreshes it. Formulas: `docs/ALGORITHMS.md`.

## Deduplication

Same workout can arrive from Strava, Garmin, WHOOP, intervals.icu, HealthKit, or
manual entry. Cross-source merge uses the existing interval-overlap + field-quality
logic in `processing.py`. Garmin is a first-class source in `SOURCE_PRIORITY` and
the per-field quality tables.

Exact fast paths:

- `strava_activity_id`
- `garmin_activity_id`

Then fuzzy ±10 minute / duration-tolerance merge. Fuzzy hits also backfill the
Garmin/Strava id columns when missing.

General priority, both for workout fields and biometrics (`SOURCE_PRIORITY` in
`processing.py`), highest to lowest:

```
garmin > whoop > intervals_icu > strava > healthkit > manual > hr_detected
```

(Manual entry is trusted over every device for `weight_kg` and `height_cm`, since a user-entered
value is more reliable than any device estimate. `hr_detected` is last: any
recorded workout wins.)

## Sport Mapping

Garmin Connect `activityType.typeKey` (lowercase snake_case) → ASTRAPHE sports
(`backend/app/services/garmin.py::_SPORT_MAP`; extend that dict for keys not
yet covered — unknown keys fall back to `other`, they don't error):

| ASTRAPHE sport | Examples |
|---|---|
| `run` | `running`, `trail_running`, `treadmill_running`, `virtual_run` |
| `bike` | `cycling`, `indoor_cycling`, `mountain_biking`, `e_bike_ride` |
| `swim` | `swimming`, `lap_swimming`, `open_water_swimming` |
| `strength` | `strength_training`, `hiit`, `indoor_cardio`, `elliptical` |
| `row` | `rowing`, `indoor_rowing`, any key containing `rowing` |
| `mobility` | `yoga`, `pilates`, `stretching`, `breathwork` |
| `other` | `walking`, `hiking`, `multi_sport`, unknown keys |

## Unofficial Login: Rate-Limit Mitigations

Garmin's SSO endpoint aggressively rate-limits repeated *logins* (account-level
429 lockouts of 48+ hours are documented after failed/rapid login attempts).
General API calls (once already logged in) are a separate, lighter-weight
limit, but `garminconnect` never retries a 429 on either — by design, it treats
401/429/4xx as "deterministic and caller-actionable" and fails fast rather than
retrying. Mitigations:

- Persist and reuse the session on every poll/backfill; never re-login with
  username/password on a routine sync.
- Pace requests during backfill/poll (`GARMIN_REQUEST_GAP_S`, 1s between calls).
- Keep the poll window small (recent days only, not a full re-backfill).
- On any 429 (`GarminRateLimitedError`), stop the current sync pass
  immediately instead of continuing to the next activity/day at the same
  pace — whatever was already saved is kept, but no further Garmin calls are
  made for that pass.
- The poll loop then holds that athlete's sync lock for
  `GARMIN_RATE_LIMIT_COOLDOWN_SEC` (30 minutes) instead of releasing it
  normally, so poll ticks inside that window skip the athlete rather than
  retrying into the same limit.
- During manual testing, avoid rapid reconnect loops against a personal account.

## Remaining Work

- Persist raw FIT to `fit_file_url` / storage (parsed streams already land).
- Strava-parity "refetch streams" control for Garmin-sourced workouts.
- Re-encrypt any pre-key plaintext `oauth_tokens` rows (any provider) after
  rolling out `OAUTH_TOKEN_ENCRYPTION_KEY` — new writes encrypt automatically;
  reads still accept legacy plaintext, but old rows stay plaintext until they
  are next written.
