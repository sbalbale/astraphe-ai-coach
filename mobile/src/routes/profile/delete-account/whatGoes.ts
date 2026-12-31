/**
 * What "Delete account" removes (Profile → Privacy → Delete account). Must match what
 * DELETE /v1/athlete does (backend/app/routers/athlete.py, services/account_deletion.py):
 * every row cascades with the auth user; streams and coach uploads are removed from
 * Storage; WHOOP and Strava (and any provider with a deregistration hook) are told to
 * drop our access (retried later if they're down); the marketing-list contact is removed.
 *
 * Connected apps say "disconnect", not "revoked": an unofficial Garmin session and an
 * Intervals.icu API key have no grant on the provider's side to revoke, and a provider
 * that's down is retried after the account is gone.
 */
export const WHAT_GOES: readonly string[] = [
  'Workouts, laps, routes and heart-rate streams',
  'Your training plan and goals',
  'Sleep, recovery, strain, weight and heart-rate history',
  'Coach chats and notes, and files you uploaded to the coach',
  'Connected apps: we disconnect Garmin, WHOOP, Strava and Intervals.icu and delete the data they sent us',
  'Your profile, settings, notification devices and mailing-list subscription'
];
