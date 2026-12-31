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

/** Copy for the unlink confirmation. Strava data is deleted on unlink (Strava API §7.4). */
export function unlinkMessage(id: ConnectableAppId | string, name: string): string {
  if (id === 'strava')
    return 'Astraphe stops syncing from Strava and deletes the activities, streams and laps it imported from Strava.';
  if (id === 'apple')
    return 'Astraphe stops reading Apple Health. Data already imported stays. To stop iOS sharing as well, turn ASTRAPHE off in the Health app (Sharing › Apps).';
  return `Astraphe stops syncing from ${name}. Data already imported stays.`;
}
