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
  /** A password-login link while that login is switched off: nothing syncs through it any more. */
  needs_reconnect?: boolean;
  /** When Garmin last sent data for this user (official connection), ISO. */
  last_push_at?: string | null;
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

/** A device name from the backend, or null when it's missing or "unknown". */
export function normalizeDeviceName(device: string | null | undefined): string | null {
  const name = (device ?? '').trim();
  if (!name || name.toLowerCase() === 'unknown') return null;
  return name;
}

/** "Garmin Forerunner 965", or just "Garmin" when the device isn't known. */
export function garminAttributionLabel(device: string | null | undefined): string {
  const name = normalizeDeviceName(device);
  if (!name) return 'Garmin';
  return /^garmin\b/i.test(name) ? name : `Garmin ${name}`;
}

/**
 * Beside the title of a view whose numbers (load, scores, trends) are derived partly from Garmin
 * data but whose data didn't come from Garmin directly: names Garmin as a contributing source
 * without crediting a Garmin device with numbers it didn't record (Garmin brand guidelines).
 */
export const GARMIN_DERIVED_LABEL = 'via Garmin';

/**
 * Ends the coach's disclaimer line when the athlete has Garmin data: the AI's insights are
 * derived partly from it, so Garmin is named as a contributing source (Garmin brand guidelines).
 */
export const GARMIN_COACH_NOTE = 'uses Garmin data';

type WorkoutLike = {
  [key: string]: unknown;
  source?: string | null;
  primary_source?: string | null;
  source_ids?: Record<string, unknown> | null;
  device_name?: string | null;
};

/** True when Garmin contributed this workout (its source, primary source or one of its merged sources). */
export function workoutFromGarmin(w: WorkoutLike | null | undefined): boolean {
  if (!w) return false;
  if (w.source === 'garmin' || w.primary_source === 'garmin') return true;
  return !!(w.source_ids && typeof w.source_ids === 'object' && 'garmin' in w.source_ids);
}

/** "Garmin Forerunner 965" for a Garmin workout, null for any other. */
export function workoutGarminLabel(w: WorkoutLike | null | undefined): string | null {
  return workoutFromGarmin(w) ? garminAttributionLabel(w?.device_name) : null;
}

type BiometricRow = {
  [key: string]: unknown;
  source?: string | null;
  metric_sources?: Record<string, unknown> | null;
  hrv_source?: string | null;
  periods?: { source?: string | null }[] | null;
};

/**
 * True when Garmin supplied any of `fields` on this daily biometrics row (`metric_sources`:
 * field → source; `hrv_source` for HRV; sleep periods carry their own source). Without
 * `fields`, any Garmin field counts.
 */
export function biometricFromGarmin(row: BiometricRow | null | undefined, fields?: readonly string[]): boolean {
  if (!row) return false;
  const ms = row.metric_sources && typeof row.metric_sources === 'object' ? row.metric_sources : {};
  const keys = fields ?? Object.keys(ms);
  if (keys.some((k) => ms[k] === 'garmin')) return true;
  if ((!fields || fields.includes('hrv_rmssd')) && row.hrv_source === 'garmin') return true;
  if (!fields || fields.some((f) => f.startsWith('sleep'))) {
    if (Array.isArray(row.periods) && row.periods.some((p) => p?.source === 'garmin')) return true;
  }
  return !fields && row.source === 'garmin';
}

/** True when Garmin supplied this night's sleep (a `sleep*` field or a sleep period). */
export function sleepFromGarmin(row: BiometricRow | null | undefined): boolean {
  if (!row) return false;
  const ms = row.metric_sources && typeof row.metric_sources === 'object' ? row.metric_sources : {};
  if (Object.entries(ms).some(([k, v]) => k.startsWith('sleep') && v === 'garmin')) return true;
  return Array.isArray(row.periods) && row.periods.some((p) => p?.source === 'garmin');
}

type SyncStatusLike = { integrations?: Record<string, { connected?: boolean; needs_reconnect?: boolean } | undefined> } | null | undefined;

/** The athlete has a Garmin link (live, or one waiting to be reconnected whose data is still here). */
export function hasGarminLink(status: SyncStatusLike): boolean {
  const g = status?.integrations?.garmin;
  return !!(g?.connected || g?.needs_reconnect);
}

/** The Garmin link needs reconnecting (password login switched off). */
export function garminNeedsReconnect(status: SyncStatusLike): boolean {
  return status?.integrations?.garmin?.needs_reconnect === true;
}

/** "Last data from Garmin: 5 min ago"; null before the first push or for a bad date. */
export function lastPushLabel(iso: string | null | undefined, now: number = Date.now()): string | null {
  if (!iso) return null;
  const t = Date.parse(iso);
  if (Number.isNaN(t)) return null;
  const mins = Math.max(0, Math.round((now - t) / 60_000));
  let rel: string;
  if (mins < 1) rel = 'just now';
  else if (mins < 60) rel = `${mins} min ago`;
  else if (mins < 24 * 60) {
    const h = Math.round(mins / 60);
    rel = `${h} hour${h === 1 ? '' : 's'} ago`;
  } else {
    const d = Math.round(mins / (24 * 60));
    rel = `${d} day${d === 1 ? '' : 's'} ago`;
  }
  return `Last data from Garmin: ${rel}`;
}

/** What Astraphe AI reads from Garmin, shown before the user is sent to Garmin's consent page. */
export const GARMIN_DATA_USED = [
  'Activities: sport, time, duration, distance, GPS location and route, heart rate, pace, power and training load',
  'All-day heart rate, resting heart rate, steps and stress',
  'Sleep (duration and stages), overnight HRV, pulse ox (SpO2), respiration and skin temperature',
  'Fitness metrics such as VO2 max',
  'Body composition: weight and body fat'
] as const;

export const GARMIN_AI_STATEMENT =
  "Astraphe AI's AI coach analyses this data to give you training and recovery guidance. " +
  'The AI model runs on servers operated by Astraphe AI (self-hosted); your Garmin data is not ' +
  'sent to third-party AI providers. AI output can be wrong and is not medical advice.';

export const GARMIN_DISCONNECT_NOTE =
  'You can disconnect at any time here or in Garmin Connect. Disconnecting deletes the data ' +
  'Astraphe AI received through this Garmin connection.';

/**
 * Unlink confirmation for the official connection. The server deletes what came through the
 * official connection and keeps older imported history. The password login is only named
 * when this server offers it.
 */
export function garminUnlinkMessage(credentialLoginEnabled: boolean): string {
  const earlier = credentialLoginEnabled
    ? 'Activities and health data imported earlier with the Garmin password login stay.'
    : 'Garmin history imported before this connection, if any, stays.';
  return `Astraphe AI disconnects from Garmin and deletes the data it received through the official Garmin connection. ${earlier}`;
}

/** Notice after the official unlink, from the DELETE response. */
export function garminUnlinkResult(
  res: { purged?: boolean; kept_history?: boolean } | null | undefined,
  credentialLoginEnabled: boolean
): string {
  const deleted = res?.purged === false ? 'Garmin disconnected.' : 'Garmin disconnected and its data deleted.';
  if (!res?.kept_history) return deleted;
  return credentialLoginEnabled
    ? `${deleted} Activities and health data imported earlier with the Garmin password login were kept.`
    : `${deleted} Garmin history imported before the official connection was kept.`;
}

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
