# Privacy Settings

## Overview

Privacy settings are managed at **Profile -> Privacy** (`mobile/src/routes/profile/privacy/+page.svelte`) and saved to `athletes.privacy_settings` (JSONB) through `PATCH /v1/athlete/profile`.

## Settings

```json
{ "marketing": false, "lock_screen_details": false, "memory_extraction": true }
```

`mobile/src/lib/privacySettings.ts` holds the defaults, the row text and `mergePrivacySettings()`, which lays the stored object over the defaults when the page loads.

### Show details on lock screen (`lock_screen_details`, default `false`)

Pushes show on the lock screen, where anyone near the phone can read them. Unless this is `true`, `send_push_to_athlete` (`backend/app/services/push.py`) replaces the title and body with generic text for the push's `data["type"]` (`lock_screen_text`, `GENERIC_PUSH_TEXT`):

| type | Generic title | Generic body |
| --- | --- | --- |
| `ready` | Your readiness is ready | Tap to see today's readiness. |
| `reply` | Your coach replied | Tap to read it. |
| `debrief` | Your coach sent a workout debrief | Tap to read it. |
| `weekly` | Your weekly summary is ready | Tap to read it. |
| `sync` | A connected app needs attention | Tap to check your connections. |
| any other | ASTRAPHE | You have a new update. Tap to open the app. |

The settings test push (`type: "test"`) holds no personal data and is sent as written. The `data` payload (deep link, conversation id, the fixed quick-reply labels) is unchanged, so tapping still opens the right screen. Only `true` turns details on; a missing setting, any other value, or a failed settings read never sends the detailed text. If the read fails, a push with a `notification_type` (which also needs the notification settings) is not sent; any other push goes out with the generic text.

The senders (`notification_scheduler.py`, `coach_notifications.py`, `routers/coach.py`) still compose the detailed text; the gate is in the one place every push passes through, so a new sender is private by default.

### Coach memory (`memory_extraction`, default `true`)

The coach keeps short notes ("memories") from chats in `coach_memories`. When this is `false`, `memory_saving_enabled()` in `backend/app/services/memory.py` makes `save_coach_memory()` refuse every save, so:

- the automatic pass after each chat turn (`extract_and_save_memories`) returns before calling the model;
- the coach's `save_memory` tool, and `update_memory` when it would rewrite a memory's text, answer `memory_off` and change nothing.

Memories already saved stay (and the coach still reads them) until the athlete deletes them or the account. If the setting can't be read, nothing is saved. The page explains that memories exist and links to the coach chat, where the athlete can ask what the coach remembers (`MEMORIES_HREF`; point it at the memory list screen once that exists).

### Anonymous AI training (`share_data`), removed

The old "Anonymous AI training" toggle was removed: nothing ever read it, and no training export exists. Its database default was `true` (`supabase/migrations/20260428000000_profile_settings.sql`). Migration `20261231224710_honest_privacy_settings.sql` changes the column default to `{"marketing": false}` and removes `share_data` from every row. The page no longer saves the key, and `PATCH /v1/athlete/profile` drops it if an older app build sends it (`RETIRED_PRIVACY_KEYS` in `backend/app/models/athlete.py`).

### Product updates (`marketing`)

When the saved payload contains `marketing`, the backend syncs the user's email to the configured Resend audience: subscribed when `true`, marked `unsubscribed` when `false` (the contact is kept).

## Your data: Download my data

**Profile -> Privacy -> Download my data** (`mobile/src/routes/profile/privacy/export/+page.svelte`) emails the export instead of downloading it in the app. In-app browsers, and the iPhone app's web view most of all, handle a large zip download badly.

1. **Email me my data** calls `POST /v1/account/export`. It needs a recent sign-in, like account deletion: if the session is older than 10 minutes the page asks for the password or an emailed code, then retries. The page says "On its way. We'll email s•••@example.com when it's ready." (the address masked). One export at a time (`409`, shown as "already putting your data together") and one a day unless the last one failed (`429`, shown with when to ask again).
2. A background job on the API pod (`backend/app/services/account_export_jobs.py`) builds the zip with the same builder as before (`account_export.write_export`), stores it in the private `account-exports` bucket at `<user_id>/<job_id>.zip`, records it in `account_export_jobs`, and emails a link to `{WEB_APP_URL}/profile/privacy/export?job=<job_id>` with the expiry time through Resend. The email holds no data and no attachment.
3. Opening the link shows a **Download** button. It calls `GET /v1/account/export/{job_id}/download` (signed in as the owner; no fresh sign-in), which returns a Storage link valid for about 5 minutes. The app opens it in the system browser sheet on iPhone; the web app lets the browser download it. An expired link (`410`), one not ready yet (`409`) or one for another account (`404`) says so, with a way to ask for a new copy.

Exports expire 7 days after the request. The daily retention job (`backend/app/services/retention.py`) removes expired files and marks the rows `expired` (an old link keeps answering "expired"), deletes the rows 30 days later, and fails jobs a restarted pod left in progress (2 hours after they started, or 6 hours after the request if they never started). Stored files past `ACCOUNT_EXPORT_MAX_BYTES` (default 40 MiB) are listed in the manifest instead of included; keep it under the Storage server's upload limit (50 MiB by default and in production). Account deletion removes the account's export files (`account_deletion.delete_storage_objects`, with its retry queue); the rows go with the auth user (`ON DELETE CASCADE`).

The `account_export_jobs` table (migration `20270101025601_account_export_jobs.sql`) is readable by its owner and written only by the service role. The bucket is private, zip only, and restrictive policies refuse all direct client access, the owner included: downloads go through the API's signed URL.

The older `GET /v1/account/export`, which streams the zip in the response, still works for API clients but is deprecated.

## Save Behavior

Each toggle saves immediately; there is no Save button. The page flips the toggle, disables the toggles while saving, sends the full `privacy_settings` object through `athleteStore.updateProfile()`, and reverts the toggle if the save fails. On success the store reloads the profile.

The backend validates `privacy_settings` as a small flat object: at most 30 keys, keys up to 40 characters, values that are booleans, numbers, short strings (200 characters max) or null.

No schema change is needed to add a flag. Add it to `DEFAULT_PRIVACY_SETTINGS` and a row list in `mobile/src/lib/privacySettings.ts`, and add any side effect in `update_athlete_profile` (`backend/app/routers/athlete.py`).

The AI coach cannot change privacy or marketing settings (`backend/app/services/athlete_profile.py` keeps them out of what the coach may edit).

## Resend Integration

Resend is the only external side effect of saving these settings.

1. The user toggles any privacy setting. The page always sends the full object (known keys plus any unknown ones it loaded), so `marketing` is in every privacy save.
2. `PATCH /v1/athlete/profile` saves the profile.
3. If the request has the user's email (`get_current_user_email`, which looks up the Supabase auth user for the bearer token) and `marketing` is in the payload, `sync_marketing_contact(email, subscribed)` in `backend/app/services/resend_service.py` runs.
4. It calls `POST https://api.resend.com/audiences/{RESEND_AUDIENCE_ID}/contacts` with `{email, unsubscribed: !subscribed}` and `Authorization: Bearer {RESEND_API_KEY}`, with a 5 s timeout. Resend upserts the contact, so it is safe to call on every save.
5. Errors are printed with a `[resend]` prefix and never fail the profile save.

Backend environment (`backend/app/config.py`):

```env
RESEND_API_KEY=
RESEND_AUDIENCE_ID=
```

If either is missing, the sync is skipped.

## Account Deletion

The privacy screen also has a Delete account button. After a confirmation dialog the frontend calls:

```http
DELETE /v1/athlete
```

On success it signs out and goes to `/auth/signin`. The backend owns the deletion flow and is the source of truth for what data is removed.
