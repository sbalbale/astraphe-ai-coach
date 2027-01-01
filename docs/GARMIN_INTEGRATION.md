# Garmin Integration

## Current Status

ASTRAPHE connects Garmin in one of two ways:

1. **Official Garmin Connect Developer Program** (the hosted service). OAuth 2.0 with PKCE,
   Starter tier. Garmin **pushes** new data to our webhooks. There is no history pull, and the
   tier allows roughly 1,000 users. Users can import history from a Garmin data-export file
   instead (a separate import feature). Code:
   [`services/garmin_official.py`](../backend/app/services/garmin_official.py) for auth and
   lifecycle, and the routes in [`routers/garmin_sync.py`](../backend/app/routers/garmin_sync.py).
   The data push handlers (activities, dailies, sleeps, HRV, body composition) live in the
   `/garmin/webhook` ingest, a separate unit.
2. **Unofficial username/password login**, using the community
   [`python-garminconnect`](https://github.com/cyberjunky/python-garminconnect) library
   ([`services/garmin.py`](../backend/app/services/garmin.py)). It is **off by default**
   (`GARMIN_CREDENTIAL_LOGIN_ENABLED=false`) and meant only for self-hosters running their own
   instance. It is not affiliated with or endorsed by Garmin, it may break at any time, and it
   may violate Garmin's terms. When it's enabled, the app shows that warning above the sign-in
   form. With the flag off, its routes return 404 and its hourly poll loop doesn't start.

Garmin migrated the Connect Developer Program from OAuth 1.0a to OAuth 2.0 PKCE. The old
OAuth 1.0a settings (`GARMIN_OAUTH_CONFIRM_URL`) have been removed.

## Configuration

Backend settings (`backend/app/config.py`):

```env
# Official program (OAuth2 PKCE). Garmin's portal calls the client id/secret the
# "consumer key"/"consumer secret". Leave unset to hide the official connect button.
GARMIN_CONSUMER_KEY=
GARMIN_CONSUMER_SECRET=
# HMAC secret of the data webhook (X-Garmin-Signature).
GARMIN_WEBHOOK_SECRET=
# Secret last path segment of the lifecycle webhook URLs registered in the portal.
# Set it (a long random value, separate from GARMIN_WEBHOOK_SECRET). Unset, the
# lifecycle URLs fall back to GARMIN_WEBHOOK_SECRET (legacy; warned at startup in
# production). python -c "import secrets; print(secrets.token_urlsafe(32))"
GARMIN_LIFECYCLE_PATH_TOKEN=
GARMIN_OAUTH2_AUTHORIZE_URL=https://connect.garmin.com/oauth2Confirm
GARMIN_OAUTH2_TOKEN_URL=https://connectapi.garmin.com/di-oauth2-service/oauth/token
GARMIN_API_BASE=https://apis.garmin.com

# Unofficial password login + poll loop (self-hosters only)
GARMIN_CREDENTIAL_LOGIN_ENABLED=false
GARMIN_SYNC_POLL_HOURS=1
GARMIN_SYNC_POLL_MINUTES=

# Fernet key encrypting oauth_tokens.access_token/refresh_token for every
# provider; required in production. See app/services/token_crypto.py.
OAUTH_TOKEN_ENCRYPTION_KEY=
```

Garmin developer portal setup:

- **Redirect URI:** `{APP_BASE_URL}/v1/sync/oauth/garmin/callback`
- **Deregistration endpoint:** `{APP_BASE_URL}/v1/sync/garmin/webhook/deregistrations/{GARMIN_LIFECYCLE_PATH_TOKEN}`
- **User Permissions Change endpoint:** `{APP_BASE_URL}/v1/sync/garmin/webhook/user-permissions/{GARMIN_LIFECYCLE_PATH_TOKEN}`
- **Data push endpoints:** see the `/garmin/webhook` ingest.

The secret path segment is redacted from access logs (`SECRET_PATH_MARKERS` in
`app/core/log_config.py`).

**Lifecycle path token.** The lifecycle URLs used to carry `GARMIN_WEBHOOK_SECRET`, which is
also the data webhook's HMAC signing key; a key that appears in URLs (portal config, proxy
and CDN logs) should not also sign requests. With `GARMIN_LIFECYCLE_PATH_TOKEN` set, the
lifecycle routes accept only that token (constant-time compare; 404 otherwise) and no longer
accept `GARMIN_WEBHOOK_SECRET` in the path. Unset, they keep accepting
`GARMIN_WEBHOOK_SECRET`, and production logs a startup warning.

To switch an existing deployment: generate a token, then **update both lifecycle URLs in the
Garmin developer portal** to end in the new token and set `GARMIN_LIFECYCLE_PATH_TOKEN` at
about the same time (deploy right after saving the portal change). Until both are done,
Garmin's deregistration and permission-change notifications get 404s; Garmin retries them,
but check the portal's delivery log afterwards. Consider rotating `GARMIN_WEBHOOK_SECRET`
afterwards, since it has been in URLs.

## Official Connect Flow (OAuth 2.0 PKCE)

This follows Garmin's "OAuth2.0 PKCE Specification" (developerportal.garmin.com, OAuth2PKCE.pdf).

1. **Consent in the app.** On Profile → Connected apps → Garmin → Connect, the app shows what
   Garmin data ASTRAPHE receives. It also explains that ASTRAPHE's self-hosted AI coach
   analyses the data and that AI output isn't medical advice, with a link to
   `LEGAL_URLS.aiTransparency` (`mobile/src/lib/legalLinks.ts`), and that disconnecting
   deletes Garmin-sourced data. The user must tick the consent box before "Continue to Garmin".
2. **`GET /v1/sync/oauth/garmin/authorize?consent=true&json_url=true[&web_return=]`**
   (signed in). The request is refused without `consent=true` (400) and when Garmin isn't
   configured (503). It then:
   - makes a signed, single-use, 10-minute `state` (`app/services/oauth_state.py`);
   - makes a PKCE `code_verifier`, 86 chars, with an S256 `code_challenge`;
   - stores the verifier and the consent time, Fernet-encrypted, in Redis as
     `garmin_pkce:{state nonce}` with a 10-minute TTL. In production a missing Redis
     refuses the request (503); in development it falls back to process memory;
   - returns Garmin's `oauth2Confirm` URL (`response_type=code`, `client_id`,
     `code_challenge`, `code_challenge_method=S256`, `redirect_uri`, `state`).
3. **`GET /v1/sync/oauth/garmin/callback?code&state`.** Verifies and burns the state, then
   takes the verifier once and exchanges the code by POSTing form data to the token URL with
   `grant_type=authorization_code`, `client_id`, `client_secret`, `code`, `code_verifier`
   and `redirect_uri`. It then reads `GET /wellness-api/rest/user/id` (`{"userId"}`, stable
   across re-registrations) and `GET /wellness-api/rest/user/permissions`. Like WHOOP and
   Strava, it **links nothing here**: the tokens are parked under a one-time result code, and
   the browser returns to the app (web return, or the `astraphe://connected` deep link
   through the "Garmin approved" landing page).
4. **`POST /v1/sync/oauth/garmin/complete {result}`** (signed in). Links only if the caller
   started the flow (403 otherwise). It upserts `oauth_tokens` with `provider='garmin'`,
   `auth_method='oauth2'`, `external_user_id` set to the Garmin user id, the encrypted tokens,
   `expires_at`, `refresh_expires_at`, `granted_permissions`, `consented_at` and
   `consent_version`. A Garmin account already linked to another ASTRAPHE account returns 409
   (unique `(provider, external_user_id)`). Nothing is backfilled.

**Tokens.** Access tokens last 24 hours (`expires_in` 86400). Refresh tokens last about 90
days (`refresh_token_expires_in`) and are **rotated on every refresh**, so the stored one is
always replaced. The 30-minute `token_refresh` loop refreshes official Garmin tokens that
expire within an hour, under the same atomic `refresh_lock_expires_at` claim WHOOP uses, so
two replicas never spend one refresh token. This keeps a working token for deregistration,
even though the Starter tier only receives pushes. If Garmin rejects a refresh token, the
connection is treated as revoked: the tokens are deleted and the data is purged.

Other routes:

- `GET /v1/sync/garmin/connection` returns `{official_available, credential_login_enabled,
  consent_version, connected, auth_method, permissions, device_model}` and no secrets.

## Disconnect, Deregistration and Permission Changes

| Event | What happens |
|---|---|
| In-app **Disconnect** (`DELETE /v1/sync/garmin`, official) | `DELETE /wellness-api/rest/user/registration` at Garmin (required for an in-app disconnect), then delete the tokens and **purge Garmin-sourced data** |
| **Account deletion** (`DELETE /v1/athlete`) | `revoke_provider_grants` also calls Garmin's DELETE registration; the rows go with the account (cascade) |
| Garmin **Deregistration** notification (user removed ASTRAPHE in Garmin Connect) | Tokens deleted, Garmin data purged (Garmin isn't called back) |
| Garmin **User Permissions Change** | Permissions re-read from Garmin (the notification's list is the fallback) and stored. If `ACTIVITY_EXPORT` was withdrawn, Garmin workouts are purged. If `HEALTH_EXPORT` was withdrawn, Garmin health data is purged. If no export permission is left, the full disconnect runs (deregister, purge, delete). If the permissions can't be determined at all, nothing is purged and the webhook answers 500 so Garmin redelivers |
| Refresh token rejected | Same as a deregistration |
| Unofficial session **Disconnect** | Stored session deleted; imported data stays (unchanged behaviour) |

**Order and retries** (`garmin_official.disconnect`):

1. Deregister at Garmin. Only 2xx or 404 count as confirmed. A 401/403 triggers one token
   refresh and a retry; a rejected refresh token means the grant is already gone. If Garmin
   doesn't confirm, **nothing changes**: an in-app disconnect returns 502 asking the user to
   retry or remove ASTRAPHE in Garmin Connect, and a webhook returns 500 so Garmin
   redelivers. Once confirmed, the stored tokens are blanked at once.
2. Purge.
3. Delete the token row last. A failed purge leaves the row in place, so a retry finds it.

Token refreshes re-read the row after taking the refresh lock. If another replica has
already rotated the refresh token, the newer token is used instead of spending the stale
one, which Garmin would reject and which would look like a revoked grant. A rejected refresh
token leads to a disconnect only if the stored token is still the one that was rejected.
A connect whose permissions read failed stores `granted_permissions = NULL` (unknown), not
an empty list.

The **purge** (`garmin_official.purge_garmin_data`) does the following:

- deletes `workouts` with `source='garmin'` and their stream blobs (`activity-streams/{athlete}/{workout}.json.gz`);
- deletes Garmin rows in `sleep_periods`, `sleep_stage_segments`, `heart_rate_series` and `weigh_ins`;
- in `biometrics`, nulls every field whose `metric_sources` entry is `garmin`, and deletes the
  row when Garmin supplied all of its fields;
- then recomputes the PMC and daily strain and drops caches.

Derived scores on mixed-source days (for example a recovery score computed partly from Garmin
HRV) are not recomputed until the next reprocess.

The lifecycle webhooks accept Garmin's notification bodies (`{"deregistrations": [{"userId": ..}]}`,
`{"userPermissionsChange": [{"userId": .., "permissions": [..]}]}`). Requests without the
right secret path segment (`GARMIN_LIFECYCLE_PATH_TOKEN`, or `GARMIN_WEBHOOK_SECRET` while
that is unset) get 404. A processing error returns 500 so Garmin redelivers, and
the handlers are idempotent. `garmin_official.handle_lifecycle_payload(db, payload)` lets a
combined webhook dispatch the same keys.

## Attribution and AI Transparency

- `mobile/src/lib/components/GarminAttribution.svelte` shows **"Garmin [device model]"**, or
  just "Garmin" until a device is known, next to Garmin data. The connections page uses it on
  the connected Garmin row. The device model is stored in `oauth_tokens.device_model` by the
  push ingest through `garmin_official.record_device_model`.
- The consent text (`mobile/src/lib/utils/garminConnect.ts`) holds the AI transparency
  statement. Bump `garmin_official.CONSENT_VERSION` when it changes materially.

## API Routes

Official ([`backend/app/routers/garmin_sync.py`](../backend/app/routers/garmin_sync.py)):

- `GET /v1/sync/garmin/connection`
- `GET /v1/sync/oauth/garmin/authorize?consent=true` (20 per hour)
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

- `GET /v1/sync/status` includes `integrations.garmin.connected`.
- `POST /v1/sync/garmin/webhook` receives official data pushes (the ingest unit).
- `POST /v1/sync/refresh-strain`

## Official API Data Ingestion

`services/garmin_official_ingest.py` turns Garmin Connect Developer Program
notifications into data. On the Starter tier Garmin only sends data as the user
syncs a device (push/ping). It has no history pull. Older history comes from a
user-uploaded Garmin export (history import), not from the API.

**Endpoint.** Every summary type can point at the same URL because the body is
keyed by summary type (`{"dailies": [...], "sleeps": [...]}`). There are two URLs
that work the same way after authentication:

- `POST /v1/sync/garmin/webhook`: checks `X-Garmin-Signature` (HMAC-SHA256 of
  the body with `GARMIN_WEBHOOK_SECRET`). 401 on mismatch, 404 with no secret.
- `POST /v1/sync/garmin/webhook/<GARMIN_WEBHOOK_PATH_TOKEN>`: Garmin's
  notification docs describe no body signature, so the registered URL can carry
  a long random secret instead. 404 for a wrong token or when unset. The token
  appears in access logs, so treat it like a credential and rotate it if logs leak.

After authentication, the handler:

1. caps the body at `GARMIN_WEBHOOK_MAX_BODY_BYTES` (16 MB), because
   `activityDetails` pushes carry per-second samples inline;
2. drops an exact redelivery of a body accepted within 7 days (Redis dedupe;
   fails open without Redis because every write is an idempotent upsert);
3. answers 200 at once and stores the data in a background task. Garmin times
   out a notification that stays open while callbacks are fetched.

**PUSH vs PING.** A push entry carries the summary inline. A ping entry is
`{userId, callbackURL}`. We fetch the callback with the user's OAuth2 bearer
token from `oauth_tokens` (`provider='garmin'`, `external_user_id` = Garmin user
id, decrypted via `token_crypto`). The bearer token is only sent to an https URL
on a host listed in `GARMIN_CALLBACK_HOSTS` (default `apis.garmin.com`, port 443,
no userinfo). Responses are capped at 16 MB (JSON) and 64 MB (FIT).

**Mapping.** Source is always `garmin`, so canonical merge, source priority and
cross-provider dedupe treat it the same as the `garminconnect` poll. The
existing mapping helpers in `services/garmin.py` are reused:

| Summary type | Stored in |
|---|---|
| `activities`, `manuallyUpdatedActivities` | `workouts` via `process_and_save_workout` (key: `garmin_activity_id` / `external_id` = activity id), plus `workouts.device_name` from `deviceName`. Multisport parents (`isParent`) are skipped; their legs arrive as their own activities. |
| `activityDetails` | the workout above, plus `samples` as Strava-shaped `activity_streams` (gzip in storage via `stream_storage`) and HR zones / TSS / strain |
| `activityFiles` (ping only) | the FIT file is downloaded and parsed (`_parse_fit`), then replaces the streams and writes `activity_laps` on the stored workout. A file that arrives before its activity summary is skipped. |
| `dailies` | resting HR → `biometrics`; `timeOffsetHeartRateSamples`, averaged into 2-minute buckets → `heart_rate_series`, then workout detection and day strain |
| `sleeps` | `biometrics` sleep fields + `sleep_periods` (external id `garmin:<date>`), `sleepLevelsMap` → `sleep_stage_segments`, `naps` → `sleep_periods` (`is_nap`); `timeOffsetSleepSpo2` (mean, 0 readings dropped) → `biometrics.spo2_pct`, same as the poll's `averageSpO2Value` |
| `hrv` | `biometrics.hrv_rmssd` (`lastNightAvg`) |
| `bodyComps` | `weigh_ins` (`save_garmin_weigh_ins`, external id `official:<summaryId>`) |
| `skinTemp` | `biometrics.skin_temp_deviation_c` (`avgDeviationCelsius`, °C from the personal baseline) for `calendarDate`, the poll's `avgSkinTempDeviationC`. A missing / non-numeric value is skipped; 0.0 is stored (Garmin only sends the summary once the baseline exists). |
| `pulseOx` / `pulseox` | `biometrics.spo2_pct`, best-effort fallback for a night whose `sleeps` summary had no SpO2: the mean of the `timeOffsetSpo2Values` samples (0 dropped) inside Garmin's own sleep window (`sleep_periods`, not a nap) for the night ending on `calendarDate` or the day after, only when they cover at least 80% of the night's minutes. Skipped when the day already has a Garmin (or unattributed) SpO2, for `onDemand` spot checks, and when the night's `sleeps` summary hasn't arrived yet. |

All of these go through `process_and_save_biometrics` with source `garmin`, so
`metric_sources` tags each field and `purge_garmin_data` (disconnect, or
`HEALTH_EXPORT` withdrawn) clears them like the other Garmin biometrics.

Acknowledged and not stored: `epochs`, `stressDetails`, `userMetrics`,
`respiration` / `allDayRespiration`, `healthSnapshot`, `bloodPressures`,
`moveIQActivities`. The poll never stored them either: there is no column for
respiration rate, VO2 max or fitness age, and nothing reads them. Account events
(`deregistrations`, `userPermissionsChange`) are handled by the OAuth connection
code, not by ingestion.

After a notification, each athlete it touched gets a day-strain refresh for each
workout day, then one TSS recompute and PMC rebuild, then the post-workout
debrief, so the coach sees the scored workout.

**Ordering and failures.** Garmin sends `activities`, `activityDetails` and
`activityFiles` as separate POSTs, in no guaranteed order:

- Ingest is serialized per athlete within a process. A save that fails (for
  example a unique-key race with another replica) is retried once.
- Streams that are already stored are kept when a later `activityDetails`
  arrives, so the FIT file's streams are never replaced by the coarser samples.
- An activity file waits up to about 50 s for its activity summary.

Ping callbacks are retried on timeouts, 429 and 5xx. Because the 200 has already
been sent, Garmin never redelivers. An entry that still fails is logged (ids and
error class) and lost. Known gaps:

- An expired access token stays expired until the OAuth connect flow refreshes it.
- The FIT file of a multisport activity is dropped, because parents aren't stored
  and their legs keep the streams from `activityDetails`.

**Attribution.** `workouts.device_name` (migration
`20261231221200_garmin_workout_device_name.sql`) holds the device model from the
activity summary, so the app can show "Garmin [device]". Daily and sleep
summaries don't name a device.

**Privacy.** Logs carry summary types, counts, ids and error class names. They
never include heart rate, sleep, HRV, weight or location values, or tokens.

**Backfill (higher tiers only).** `request_backfill(db, athlete_id,
summary_type, start, end)` calls
`GET {GARMIN_API_BASE}/backfill/{summaryType}?summaryStartTimeInSeconds=&summaryEndTimeInSeconds=`
with the user's bearer token, in windows of at most 90 days. Garmin answers 202
and later delivers the data through the same webhook. A 409 means the range was
already requested. It raises `GarminBackfillDisabled` unless
`GARMIN_BACKFILL_ENABLED=true`, and the Starter tier has no backfill. Nothing calls it
automatically.

**Config.**

```bash
GARMIN_WEBHOOK_SECRET=            # required; the endpoint 404s without it
GARMIN_LIFECYCLE_PATH_TOKEN=      # lifecycle URL token; unset falls back to GARMIN_WEBHOOK_SECRET
GARMIN_API_BASE=https://apis.garmin.com/wellness-api/rest
GARMIN_CALLBACK_HOSTS=apis.garmin.com
GARMIN_BACKFILL_ENABLED=false
GARMIN_WEBHOOK_PATH_TOKEN=        # optional; enables /garmin/webhook/<token>
GARMIN_WEBHOOK_MAX_BODY_BYTES=16777216
```

## Data Model

Garmin contributes to:

- `oauth_tokens` (official): `provider='garmin'`, `auth_method='oauth2'`,
  `external_user_id` = Garmin API user id, `access_token`/`refresh_token` (Fernet),
  `expires_at`, `refresh_expires_at`, `granted_permissions`, `consented_at`,
  `consent_version`, `device_model` (migration `20261231221100_garmin_official_oauth2.sql`).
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
  `strava_activity_id`), `elevation_gain_m`, and `calories`.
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

Garmin has no self-serve OAuth for this product. Connection is credential-based:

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

- Started at FastAPI startup (`garmin.poll_loop`, wired in `main.py`).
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

## Rate-Limit Mitigations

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
