/** Which Connected-apps rows can be connected right now. */
export type ConnectableAppId = 'strava' | 'whoop' | 'garmin' | 'apple';

/** Not offered yet. Someone already linked can still unlink. */
export const COMING_SOON_APPS: ReadonlySet<ConnectableAppId> = new Set();

/**
 * Read on the phone itself: Apple Health (HealthKit) has no server API, so it can only be
 * connected in the iOS app. Elsewhere a linked one can still unlink.
 */
export const IOS_ONLY_APPS: ReadonlySet<ConnectableAppId> = new Set(['apple']);

/**
 * Off unless the backend says otherwise: Strava's API terms bar using its data with an AI
 * coach, so the backend runs with STRAVA_ENABLED=false, refuses to connect and reports
 * `available: false` in /sync/status. Someone already linked can still unlink.
 */
export const UNAVAILABLE_APPS: ReadonlySet<ConnectableAppId> = new Set(['strava']);

/**
 * The badge shown instead of a Connect button, or null when Connect/Unlink applies.
 * `available` is the backend's `integrations.<id>.available`; a gated app (UNAVAILABLE_APPS)
 * is connectable only when it is exactly true. `onIos`: running in the native iOS app.
 */
export function connectBadge(
  id: ConnectableAppId,
  connected: boolean,
  available?: boolean,
  onIos = false
): 'Not available' | 'Soon' | 'iPhone app' | null {
  if (connected) return null;
  if (available === false || (UNAVAILABLE_APPS.has(id) && available !== true)) return 'Not available';
  if (IOS_ONLY_APPS.has(id) && !onIos) return 'iPhone app';
  if (COMING_SOON_APPS.has(id)) return 'Soon';
  return null;
}

/**
 * Copy for the unlink confirmation. Unlinking deletes the data Strava (Strava API §7.4),
 * WHOOP (WHOOP API terms §4.2(b)) and Intervals.icu sent (DELETE /v1/sync/{provider}).
 */
export function unlinkMessage(id: ConnectableAppId | string, name: string): string {
  switch (id) {
    case 'strava':
      return 'Astraphe AI stops syncing from Strava and deletes the activities, streams and laps it imported from Strava.';
    case 'whoop':
      return 'Astraphe AI stops syncing from WHOOP and deletes the workouts, sleep, recovery and heart-rate data it imported from WHOOP.';
    case 'apple':
    case 'healthkit':
      return 'Astraphe AI stops reading Apple Health and deletes the workouts, sleep, heart-rate and weight data it imported from Apple Health. To stop iOS sharing as well, turn Astraphe AI off in the Health app (Sharing › Apps).';
    case 'intervals_icu':
      return 'Astraphe AI stops syncing from Intervals.icu and deletes the activities, streams and wellness data it imported from Intervals.icu.';
    default:
      return `Astraphe AI stops syncing from ${name}. Data already imported stays.`;
  }
}

/**
 * Whether an unlink deleted the provider's data server-side, from the DELETE response:
 * Strava, WHOOP, Intervals.icu and Apple Health always purge; Garmin reports `purged` (the
 * official connection purges, a password-login session keeps its data). The app then drops
 * its cached copies so the deleted data doesn't stay on screen.
 */
export function unlinkDeletedData(provider: string, res: { purged?: unknown } | null | undefined): boolean {
  return provider !== 'garmin' || res?.purged === true;
}
