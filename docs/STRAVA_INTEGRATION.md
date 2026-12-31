# Strava Integration

## Disabled (`STRAVA_ENABLED=false`)

Strava is **switched off by default** and stays off until Strava gives written permission. Strava's API Agreement, in force since 2026-06-01, forbids using Strava data with AI (§5.3), building embeddings or indexes from it (§5.5), disclosing it to AI providers (§5.10), exposing it over MCP (§5.16(b)), caching it longer than 7 days (§6.2) and keeping it after the athlete deauthorizes (§7.4). Astraphe's coach is an AI model and the app has an MCP server, so the integration can't run as-is.

While `STRAVA_ENABLED` is false (`backend/app/config.py`):

- `GET /v1/sync/oauth/strava/authorize`, `GET /v1/sync/oauth/strava/callback`, `POST /v1/sync/oauth/strava/complete`, `POST /v1/sync/strava/backfill`, `POST /v1/activities/{id}/hydrate-streams` and `POST /v1/activities/{id}/refetch-strava` return **404** with the message "Strava isn't available in Astraphe…" (`strava.require_strava_enabled`).
- The startup backfill doesn't run, and webhook `create`/`update` events are ignored. `ingest_strava_activity`, `backfill_historical_data`, `backfill_recent` and the stream hydration task also return early.
- `GET /v1/sync/status` reports `strava.available: false`. The Connected apps screen shows Strava as **Not available**; someone already linked still gets **Unlink**.
- The webhook **still honours deletion**, even while the flag is off:
  - Athlete deauthorization (`object_type: "athlete"`, `updates.authorized: "false"`): the athlete's Strava tokens are deleted at once, and every Strava-sourced workout, stream and lap is purged right after the 200 (§7.4). The athlete is matched by the token's `external_user_id`, or by `athletes.strava_athlete_id` if the token is already gone.
  - Activity `delete`: a Strava-only workout is deleted together with its streams (row and Storage object) and laps. On a workout another provider also recorded, only Strava's part is removed (§6.3).
- **Unlinking Strava** (`DELETE /v1/sync/strava`) revokes the grant at Strava, purges all Strava-sourced data, then deletes the tokens. The workouts are purged before the token and `athletes.strava_athlete_id` are removed, so if the purge fails (500) Strava still shows as linked and Unlink can be retried (the purge is idempotent). A deauthorization purge also clears the link last, so a repeated event can still find the athlete.
- Defense in depth: the coach and MCP never see Strava-sourced workouts (Strava-only, or merged where Strava's metrics won), even if the flag is turned back on. `app/services/data_sources.py` (`exclude_strava_sourced`, `is_strava_sourced`) filters `coach_workout_data.query_workouts` / `fetch_workout_by_id` and the stream-window tool. The MCP server also runs every tool result through `scrub_strava_tool_result` (`mcp-server/astraphe_mcp/tools/_call.py`).

### What counts as Strava data (`app/services/strava_purge.py`)

A canonical workout records every provider that matched it: the creating `source`, `source_ids` (one key per provider) and `garmin_activity_id`.

- **Strava-only workout** (Strava touched it and no other provider did): the row is deleted. `activity_streams` and `activity_laps` cascade, and the gzip stream object in the `activity-streams` bucket is removed.
- **Merged workout** (Strava plus Garmin, WHOOP, Intervals.icu, HealthKit or manual): the row stays. `strava_activity_id`, `raw_strava_payload`, `strava_streams_fetched`, `splits_metric`, `splits_standard`, `intervals` and `intervals_source` are cleared, because only Strava ingest writes them. Strava ids come out of `source_ids`, and `source`/`primary_source` move to the best remaining provider. Strava laps (Strava's lap JSON has `resource_state`) are deleted.
- **Streams on a merged workout:** Strava ingest reuses a stream that's already stored instead of fetching its own (unless a refetch was forced), and Garmin skips fetching when one exists. So the stream belongs to whichever provider created the workout. On a workout Garmin or Intervals.icu created, it's kept and counted as `ambiguous_streams_kept` (`--purge-ambiguous-streams` deletes these too). On any other workout, Strava wrote it, and it's deleted.
- **Shared metrics:** columns like HR, distance and TSS come from the highest-ranked provider (`SOURCE_PRIORITY`: Garmin > WHOOP > Intervals.icu > Strava > HealthKit > manual). When Strava outranked everything else on the workout (`primary_source = strava`, so only HealthKit or a manual entry was merged), those metrics were Strava's. They're cleared (title, distance, elevation, calories, power, pace, HR, HR zones, TSS, strain); timing and sport stay.
- **Multi-device duplicates:** an activity `delete` on a workout that also holds another Strava recording removes only that activity's id and detail, not the row.
- After a purge, the athlete's PMC (CTL/ATL/TSB) and day strain are rebuilt.

### One-time purge of existing data

Run this once after deploying with `STRAVA_ENABLED=false`, from `backend/` with the production service-role env:

```sh
python scripts/purge_strava_data.py --dry-run     # counts only
python scripts/purge_strava_data.py --apply       # revoke grants, delete tokens + data, rebuild PMC
```

Options: `--athlete-id <uuid>`, `--no-deauthorize`, `--purge-ambiguous-streams`, `--skip-recompute`. Re-running it is safe.

Not covered by the purge: coach chat messages and memories that quote Strava data (they're not tagged by source), and old copies in database backups.

To turn Strava back on (only with Strava's written permission), set `STRAVA_ENABLED=true`. The coach and MCP filters stay in place.

## Implementation

Strava is implemented as a first-class integration in the backend (`backend/app/services/strava.py`, `backend/app/routers/sync.py`, `backend/app/routers/activity_detail.py`).

Implemented pieces:

- OAuth 2.0 authorize/callback flow with a signed `state`.
- Webhook verification and event ingestion.
- Owner verification using the authenticated Strava athlete ID.
- Token refresh and storage in `oauth_tokens`.
- Manual backfill, plus a startup backfill of the last 24 hours to recover webhooks missed during a deploy or restart.
- Activity detail ingestion into `workouts`.
- Stream and lap storage in `activity_streams` and `activity_laps`.
- Activity detail routes for streams, laps, intervals, refetch/hydration, and zones.
- Sport normalization to ASTRAPHE sports, including `row`.

## Configuration

Backend settings:

```env
STRAVA_CLIENT_ID=
STRAVA_CLIENT_SECRET=
STRAVA_WEBHOOK_VERIFY_TOKEN=
STRAVA_WEBHOOK_SUBSCRIPTION_ID=
STRAVA_WEBHOOK_PATH_SECRET=
STRAVA_STARTUP_BACKFILL_ENABLED=true
STRAVA_STARTUP_BACKFILL_HOURS=24
APP_BASE_URL=http://localhost:8000
MOBILE_DEEP_LINK_SCHEME=astraphe
```

Webhook events are accepted only when `STRAVA_WEBHOOK_SUBSCRIPTION_ID` is set and matches (compared in constant time). Strava doesn't sign payloads, so the callback URL also carries a random secret: with `STRAVA_WEBHOOK_PATH_SECRET` set, the subscription points at `{APP_BASE_URL}/v1/sync/strava/webhook/{STRAVA_WEBHOOK_PATH_SECRET}` and every other path returns 404. While it is unset the legacy `{APP_BASE_URL}/v1/sync/strava/webhook` route keeps working and the backend logs a startup warning. `STRAVA_WEBHOOK_VERIFY_TOKEN` must be non-empty or subscription verification is refused. Repeats of the same event (`owner_id`, `object_id`, `aspect_type` and the `updates` payload) within `STRAVA_WEBHOOK_DEDUPE_SECONDS` (default 30) are dropped (Redis; skipped if Redis is down), and the route has its own per-IP limit, `STRAVA_WEBHOOK_RATE_LIMIT_RPM` (default 600).

To turn on (or rotate) the path secret: generate one with `python -c "import secrets; print(secrets.token_urlsafe(32))"`, set `STRAVA_WEBHOOK_PATH_SECRET` in the backend env and deploy, then put the same secret (and verify token) in `backend/.env` and run `python backend/scripts/register_strava_webhook.py`. The script first checks that the deployed backend answers verification on the new callback and stops before deleting anything if it doesn't; then it deletes the old subscription (Strava allows one per app), registers the new callback and writes the new `STRAVA_WEBHOOK_SUBSCRIPTION_ID` to `backend/.env`. Set that id in the deployed env and redeploy. Events are dropped in two windows: from the first deploy until the re-registration (they go to the old, now-404 path), and from the re-registration until the redeploy with the new subscription id. The startup backfill (`STRAVA_STARTUP_BACKFILL_HOURS`) on that redeploy picks them up. `backend/app/services/strava_webhook_sub.py` checks the registered callback in development.

Set the Strava app callback domain to the production API host. Locally, expose the backend with ngrok or Cloudflare Tunnel and update `APP_BASE_URL` to the public URL when testing OAuth/webhooks.

## API Routes

OAuth:

- `GET /v1/sync/oauth/strava/authorize`
- `GET /v1/sync/oauth/strava/callback`

Webhooks:

- `GET /v1/sync/strava/webhook/{secret}`: subscription verification.
- `POST /v1/sync/strava/webhook/{secret}`: activity event receiver.
- `GET`/`POST /v1/sync/strava/webhook`: legacy routes, served only while `STRAVA_WEBHOOK_PATH_SECRET` is unset.

Backfill and status:

- `POST /v1/sync/strava/backfill?days=90` (3 per hour)
- `GET /v1/sync/status`
- `DELETE /v1/sync/strava`

Activity detail:

- `GET /v1/activities/{workout_id}/detail` (preferred — streams, laps, intervals, zones)
- `GET /v1/activities/{workout_id}/streams`
- `GET /v1/activities/{workout_id}/laps`
- `GET /v1/activities/{workout_id}/intervals`
- `POST /v1/activities/{workout_id}/hydrate-streams` (30 per hour)
- `POST /v1/activities/{workout_id}/refetch-strava` (20 per hour)
- `GET /v1/activities/{workout_id}/zones`

## Data Model

Strava contributes to these tables:

- `oauth_tokens`: provider `strava`, access/refresh token, expiry, scopes, and provider metadata.
  `access_token`/`refresh_token` are encrypted at rest with `OAUTH_TOKEN_ENCRYPTION_KEY`
  (Fernet; see `backend/app/services/token_crypto.py`) when that key is configured —
  legacy plaintext rows still read correctly.
- `workouts`: canonical activity summary with `source='strava'`.
- `activity_streams`: per-second stream arrays and metadata.
- `activity_laps`: lap/split detail rows.

`workouts.source` accepts `strava`. `workouts.sport` accepts `run`, `bike`, `swim`, `strength`, `row`, `mobility`, and `other`.

## OAuth Flow

```text
Mobile profile/connections screen
  -> GET /v1/sync/oauth/strava/authorize
  -> Strava consent
  -> GET /v1/sync/oauth/strava/callback?code=...
  -> backend exchanges code for token
  -> backend stores token + owner mapping
  -> backend redirects to app/web return target
  -> optional recent activity import/backfill
```

The authorize URL requests `activity:read_all,profile:read_all` with `approval_prompt=force`, so Strava always shows the consent screen.

## Webhook Flow

```text
Strava activity event
  -> GET challenge during subscription setup (checks STRAVA_WEBHOOK_VERIFY_TOKEN)
  -> POST create/update/delete events
  -> drop events for another subscription_id (when configured) or an unknown owner
  -> map owner_id to the stored Strava token's athlete
  -> create/update: fetch activity detail in the background, upsert workout + streams/laps
  -> delete: delete the Strava-only workout (streams, laps, Storage object); strip Strava's part from a merged one
Strava athlete event (authorized: "false")
  -> delete the athlete's Strava tokens, then purge all Strava-sourced data in the background
```

With `STRAVA_ENABLED=false`, only the delete and deauthorization paths run.

Strava webhooks are intentionally event-driven. Apart from the startup backfill, Strava is not polled on a schedule.

## Streams And Laps

Streams are used for intra-workout detail such as:

- `time`
- `heartrate`
- `watts`
- `cadence`
- `velocity_smooth`
- `altitude`
- `distance`
- `latlng`
- `grade_smooth`

Laps are stored separately so workout detail screens can show interval/split summaries without loading the full stream payload.

Detail, stream and zone responses are cached in Redis when it is configured.

## Deduplication

The same workout session can arrive from Strava, Garmin, WHOOP, intervals.icu,
HealthKit, or manual entry. `processing.py`'s canonical merge engine
(`_find_or_create_canonical_workout_sync`) handles this for every source, not
just Strava:

- Exact fast paths: `strava_activity_id` and `garmin_activity_id` (both unique
  columns on `workouts`) match a session to its existing canonical row instantly.
- Otherwise, fuzzy matching scores candidate workouts within a ±10 minute
  window by interval overlap, sport compatibility, and duration ratio, and
  merges into the best match.
- On merge, `source_ids` (JSONB) accumulates every provider's id for that
  session, and `primary_source` is elevated by `SOURCE_PRIORITY` order —
  higher-priority sources' data wins per field, via the `_QUALITY_FIELD_SOURCES`
  table, rather than one source unconditionally overwriting another.

General source priority, both for workout fields and biometrics
(`SOURCE_PRIORITY` in `processing.py`), highest to lowest:

```
garmin > whoop > intervals_icu > strava > healthkit > manual > hr_detected
```

(Manual entry is trusted over every device for `weight_kg`/`height_cm`
specifically — a user-entered value is more reliable than any device estimate.
`hr_detected` workouts, found in all-day heart rate, yield to any recorded one.)

## Sport Mapping

Strava sport types are normalized to ASTRAPHE's canonical sport tokens (`SPORT_CANONICAL` in `processing.py`, case-insensitive):

| ASTRAPHE sport | Examples |
|---|---|
| `run` | Run, TrailRun, VirtualRun |
| `bike` | Ride, VirtualRide, EBikeRide |
| `row` | Rowing, VirtualRow, IndoorRow |
| `swim` | Swim, OpenWaterSwim, VirtualSwim |
| `strength` | WeightTraining, Workout, Crossfit |
| `mobility` | Yoga, Stretching, Pilates |
| `other` | Walk, Hike, unknown types |

## Remaining Work

The backend has the core Strava plumbing. Product polish remains around:

- Richer mobile workout detail visualizations.
- Deeper cross-source merge rules for near-duplicate workouts.
- User-facing repair flows for failed stream/lap hydration.
- Segment/best-effort analysis.
- More explicit rate-limit backoff for large historical imports.
