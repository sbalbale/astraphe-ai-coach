/**
 * Garmin connect helpers (connections page).
 *
 * The hosted service connects Garmin through the official Garmin Connect Developer
 * Program (OAuth 2.0 PKCE, `GET /v1/sync/oauth/garmin/authorize?consent=true`). Before
 * that, the app shows the consent text below: what Garmin data is used, and that the
 * self-hosted AI coach processes it. The old username/password login is only offered
 * when the server enables it (self-hosters), with an "unofficial" warning.
 */

export interface GarminConnectionInfo {
  official_available: boolean;
  credential_login_enabled: boolean;
  consent_version?: string;
  connected: boolean;
  auth_method: 'oauth2' | 'credential' | null;
  permissions: string[];
  device_model: string | null;
}

export type GarminConnectMode = 'official' | 'credential' | 'choice' | 'unavailable';

/** How "Connect" behaves for Garmin on this server. */
export function garminConnectMode(info: GarminConnectionInfo | null | undefined): GarminConnectMode {
  if (!info) return 'unavailable';
  if (info.official_available && info.credential_login_enabled) return 'choice';
  if (info.official_available) return 'official';
  if (info.credential_login_enabled) return 'credential';
  return 'unavailable';
}

/** "Garmin Forerunner 965", or just "Garmin" when the device isn't known yet. */
export function garminAttributionLabel(device: string | null | undefined): string {
  const name = (device ?? '').trim();
  if (!name) return 'Garmin';
  return /^garmin\b/i.test(name) ? name : `Garmin ${name}`;
}

/** What Astraphe AI reads from Garmin, shown before the user is sent to Garmin's consent page. */
export const GARMIN_DATA_USED = [
  'Activities: sport, time, duration, distance, heart rate, pace, power and training load',
  'Daily summaries: resting heart rate, steps and stress',
  'Sleep (duration and stages) and overnight HRV',
  'Body composition: weight'
] as const;

export const GARMIN_AI_STATEMENT =
  "Astraphe AI's AI coach analyses this data to give you training and recovery guidance. " +
  'The AI model runs on servers operated by Astraphe AI (self-hosted); your Garmin data is not ' +
  'sent to third-party AI providers. AI output can be wrong and is not medical advice.';

export const GARMIN_DISCONNECT_NOTE =
  'You can disconnect at any time here or in Garmin Connect. Disconnecting deletes the data ' +
  'Astraphe AI received from Garmin.';

export const GARMIN_UNOFFICIAL_WARNING =
  "Unofficial: this sign-in uses a community library, not Garmin's official API. It is not " +
  "affiliated with or endorsed by Garmin, may stop working at any time, and may violate Garmin's " +
  'terms of use. Use it only on a server you run for yourself.';

/** Garmin permission names, for the connected-row summary. */
export function garminPermissionLabels(perms: readonly string[] | null | undefined): string[] {
  const names: Record<string, string> = {
    ACTIVITY_EXPORT: 'Activities',
    HEALTH_EXPORT: 'Health',
    WORKOUT_IMPORT: 'Workouts to Garmin',
    COURSE_IMPORT: 'Courses to Garmin',
    MCT_EXPORT: 'Cycle tracking'
  };
  return (perms ?? []).map((p) => names[p] ?? p);
}
