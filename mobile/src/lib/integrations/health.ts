/**
 * Apple Health (HealthKit), read only.
 *
 * HealthKit has no server API, so the iOS app reads what the user allowed (sleep, resting
 * heart rate, HRV, workouts, weight) on the device and posts it to POST /v1/healthkit/sync,
 * which saves it under source `healthkit` through the same paths as every other provider.
 * Astraphe AI never writes to Apple Health (`write: []`), and the data is not stored in iCloud.
 *
 * Order (App Store guideline 5.1.3): the in-app explainer (healthKitConsent.ts) first, then
 * iOS's own permission sheet (`requestPermissions`), then POST /v1/healthkit/connect.
 *
 * Workouts need `startDate` / `uuid`, which @interval-health/capacitor-health 2.0.0 adds only
 * with the patch in mobile/patches (it otherwise reports just the day).
 */
import { Health, type HealthDataType } from '@interval-health/capacitor-health';
import { api } from '$lib/api';
import { reportError } from '$lib/clientLog';
import {
  forgetHealthKitDevice,
  isHealthKitAvailable,
  isHealthKitDeviceAuthorized,
  readHealthKitLastSync as readLastSync,
  setHealthKitDeviceAuthorized,
  writeHealthKitLastSync as writeLastSync
} from './healthSyncState';

/** What the permission sheet asks for. 'heart' covers resting heart rate, HRV and workout heart rate. */
export const HEALTHKIT_READ_TYPES: HealthDataType[] = ['sleep', 'heart', 'workout', 'weight'];

const FIRST_SYNC_DAYS = 14;
const MAX_SYNC_DAYS = 30; // the server's window
const OVERLAP_DAYS = 2; // re-read the last two days: late Watch uploads, sleep
// What the server saves per sync (backend MAX_DAYS / MAX_WORKOUTS / MAX_WEIGH_INS).
const MAX_DAYS = 31;
const MAX_WORKOUTS = 200;
const MAX_WEIGH_INS = 200;
const DEFAULT_MIN_INTERVAL_MS = 60 * 60_000;
const MILE_M = 1609.344;

// --- Payload sent to POST /v1/healthkit/sync (see backend/app/routers/healthkit.py) ----------

export interface HealthKitSleepPayload {
  start: string;
  end: string;
  asleep_min: number;
  deep_min?: number;
  rem_min?: number;
  core_min?: number;
}

export interface HealthKitDayPayload {
  date: string;
  resting_hr?: number;
  hrv_ms?: number;
  sleep?: HealthKitSleepPayload;
}

export interface HealthKitWorkoutPayload {
  uuid: string;
  activity_type: string;
  start: string;
  end?: string;
  duration_s: number;
  distance_m?: number;
  calories?: number;
  avg_hr?: number;
  max_hr?: number;
}

export interface HealthKitWeighInPayload {
  date: string;
  measured_at: string;
  weight_kg: number;
}

export interface HealthKitSyncPayload {
  days: HealthKitDayPayload[];
  workouts: HealthKitWorkoutPayload[];
  weigh_ins: HealthKitWeighInPayload[];
}

export interface HealthKitSyncResult {
  days: number;
  workouts: number;
  weigh_ins: number;
}

// --- What the plugin returns (readSamples(...).samples, per data type) -----------------------

type Raw = Record<string, unknown>;

export interface HealthKitRaw {
  heart: Raw[];
  sleep: Raw[];
  workouts: Raw[];
  weight: Raw[];
}

function num(v: unknown): number | undefined {
  return typeof v === 'number' && Number.isFinite(v) ? v : undefined;
}

function str(v: unknown): string | undefined {
  return typeof v === 'string' && v.trim() ? v : undefined;
}

function isoDay(v: unknown): string | undefined {
  const s = str(v);
  return s && /^\d{4}-\d{2}-\d{2}/.test(s) ? s.slice(0, 10) : undefined;
}

/** The local calendar day of an instant, YYYY-MM-DD. */
export function localDay(d: Date): string {
  const p = (n: number) => String(n).padStart(2, '0');
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}`;
}

const hoursToMin = (h: number | undefined) => (h === undefined ? undefined : Math.round(h * 60));

const STAGE_KEY: Record<string, 'deep' | 'rem' | 'core' | 'asleep' | 'awake'> = {
  HKCategoryValueSleepAnalysisAsleepDeep: 'deep',
  HKCategoryValueSleepAnalysisAsleepREM: 'rem',
  HKCategoryValueSleepAnalysisAsleepCore: 'core',
  HKCategoryValueSleepAnalysisAsleepUnspecified: 'asleep',
  HKCategoryValueSleepAnalysisAsleep: 'asleep',
  HKCategoryValueSleepAnalysisAwake: 'awake'
};

/**
 * The night: the day's longest session, with time asleep and stages from that session's own
 * segments (the plugin's day totals also count naps). Overlapping segments (Watch and a
 * phone app both recording) count once.
 */
function sleepFor(rec: Raw): HealthKitSleepPayload | undefined {
  const sessions = Array.isArray(rec.mergedSessions) ? (rec.mergedSessions as Raw[]) : [];
  let best: { start: string; end: string; ms: number; segments: Raw[] } | undefined;
  for (const s of sessions) {
    const start = str(s.start);
    const end = str(s.end);
    if (!start || !end) continue;
    const ms = Date.parse(end) - Date.parse(start);
    if (Number.isFinite(ms) && ms > 0 && (!best || ms > best.ms)) {
      best = { start, end, ms, segments: Array.isArray(s.segments) ? (s.segments as Raw[]) : [] };
    }
  }
  if (!best) return undefined;
  const mins = { deep: 0, rem: 0, core: 0, asleep: 0, awake: 0 };
  const segs = best.segments
    .map((g) => ({ a: Date.parse(str(g.start) ?? ''), b: Date.parse(str(g.end) ?? ''), k: STAGE_KEY[str(g.stage) ?? ''] }))
    .filter((g) => g.k && Number.isFinite(g.a) && Number.isFinite(g.b) && g.b > g.a)
    .sort((x, y) => x.a - y.a);
  let cursor = -Infinity;
  for (const g of segs) {
    const from = Math.max(g.a, cursor);
    if (g.b <= from) continue;
    mins[g.k!] += (g.b - from) / 60_000;
    cursor = g.b;
  }
  const asleep = Math.round(mins.deep + mins.rem + mins.core + mins.asleep);
  if (asleep <= 0) return undefined;
  const out: HealthKitSleepPayload = {
    start: best.start,
    end: best.end,
    asleep_min: Math.min(asleep, Math.round(best.ms / 60_000))
  };
  if (mins.deep || mins.rem || mins.core) {
    Object.assign(out, { deep_min: Math.round(mins.deep), rem_min: Math.round(mins.rem), core_min: Math.round(mins.core) });
  }
  return out;
}

/**
 * Plugin output -> the sync payload (units: minutes, kg, metres, bpm, ms). `fromDay`
 * (YYYY-MM-DD): days before it are dropped. The plugin's sleep query reaches 12 h before the
 * window, so an earlier day can come back with only part of its sleep, and it would replace
 * the full one already stored.
 */
export function buildSyncPayload(raw: HealthKitRaw, fromDay?: string): HealthKitSyncPayload {
  const days = new Map<string, HealthKitDayPayload>();
  const keep = (date: string | undefined): date is string => !!date && (!fromDay || date >= fromDay);
  const dayOf = (date: string) => {
    let d = days.get(date);
    if (!d) days.set(date, (d = { date }));
    return d;
  };
  for (const rec of raw.heart) {
    const date = isoDay(rec.date);
    if (!keep(date)) continue;
    const resting = num(rec.restingBpm);
    const hrv = num(rec.hrv); // SDNN, ms
    if (resting === undefined && hrv === undefined) continue;
    const d = dayOf(date);
    if (resting !== undefined) d.resting_hr = resting;
    if (hrv !== undefined) d.hrv_ms = hrv;
  }
  for (const rec of raw.sleep) {
    const date = isoDay(rec.date);
    const sleep = keep(date) ? sleepFor(rec) : undefined;
    if (date && sleep) dayOf(date).sleep = sleep;
  }

  const workouts: HealthKitWorkoutPayload[] = [];
  for (const w of raw.workouts) {
    const uuid = str(w.uuid);
    const start = str(w.startDate);
    const duration = num(w.durationSeconds) ?? (num(w.duration) !== undefined ? num(w.duration)! * 60 : undefined);
    // Without the start time (unpatched plugin) a workout can't be placed or de-duplicated.
    if (!uuid || !start || !duration || duration <= 0) continue;
    const miles = num(w.distance);
    workouts.push({
      uuid,
      activity_type: str(w.type) ?? 'Other',
      start,
      end: str(w.endDate),
      duration_s: Math.round(duration),
      distance_m: miles !== undefined && miles > 0 ? Math.round(miles * MILE_M) : undefined,
      calories: num(w.calories),
      avg_hr: num(w.avgHeartRate),
      max_hr: num(w.maxHeartRate)
    });
  }

  const weigh_ins: HealthKitWeighInPayload[] = [];
  for (const s of raw.weight) {
    const kg = num(s.value);
    const at = str(s.startDate);
    const t = at ? new Date(at) : undefined;
    if (kg === undefined || !at || !t || Number.isNaN(t.getTime())) continue;
    weigh_ins.push({ date: localDay(t), measured_at: at, weight_kg: kg });
  }

  // Newest first within the server's per-sync limits.
  return {
    days: [...days.values()].sort((a, b) => a.date.localeCompare(b.date)).slice(-MAX_DAYS),
    workouts: workouts.sort((a, b) => Date.parse(a.start) - Date.parse(b.start)).slice(-MAX_WORKOUTS),
    weigh_ins: weigh_ins.sort((a, b) => Date.parse(a.measured_at) - Date.parse(b.measured_at)).slice(-MAX_WEIGH_INS)
  };
}

function localMidnight(ms: number): Date {
  const d = new Date(ms);
  d.setHours(0, 0, 0, 0);
  return d;
}

/**
 * Where the next sync starts reading: local midnight of the day of the last sync minus two
 * days (14 days the first time), never more than 30 days back. Whole days, so each day's
 * sleep is read in full.
 */
export function syncWindowStart(now: number, lastSync: number | null): Date {
  const floor = localMidnight(now - (MAX_SYNC_DAYS - 1) * 86_400_000);
  const from = localMidnight(
    lastSync === null ? now - (FIRST_SYNC_DAYS - 1) * 86_400_000 : lastSync - OVERLAP_DAYS * 86_400_000
  );
  return from > floor ? from : floor;
}

async function read(dataType: HealthDataType, startDate: Date, endDate: Date): Promise<Raw[] | null> {
  try {
    const res = await Health.readSamples({
      dataType,
      startDate: startDate.toISOString(),
      endDate: endDate.toISOString()
    });
    return (res?.samples ?? []) as unknown as Raw[];
  } catch (e) {
    // One failed type must not stop the others; null keeps the window for the next sync.
    reportError(e, `health.read.${dataType}`);
    return null;
  }
}

let inFlight: Promise<HealthKitSyncResult | null> | null = null;

export class HealthIntegration {
  /** Apple Health exists only in the iOS app. */
  static isAvailable(): boolean {
    return isHealthKitAvailable();
  }

  /**
   * iOS's permission sheet, read only. Call only after the user accepted the in-app
   * explainer. iOS never says which read types were allowed; true means the sheet was shown.
   */
  static async requestPermissions(): Promise<boolean> {
    if (!this.isAvailable()) return false;
    try {
      await Health.requestAuthorization({ read: HEALTHKIT_READ_TYPES, write: [] });
      return true;
    } catch (e) {
      reportError(e, 'health.requestPermissions');
      return false;
    }
  }

  /** Read the window since the last sync and send it. Null when not on iOS. Throws ApiError. */
  static async syncRecentData(now: Date = new Date()): Promise<HealthKitSyncResult | null> {
    if (!this.isAvailable()) return null;
    if (inFlight) return inFlight;
    inFlight = (async () => {
      const start = syncWindowStart(now.getTime(), readLastSync());
      const [heart, sleep, workouts, weight] = await Promise.all([
        read('heart', start, now),
        read('sleep', start, now),
        read('workout', start, now),
        read('weight', start, now)
      ]);
      const payload = buildSyncPayload(
        { heart: heart ?? [], sleep: sleep ?? [], workouts: workouts ?? [], weight: weight ?? [] },
        localDay(start)
      );
      const res = (await api.post(
        '/v1/healthkit/sync',
        payload,
        "Couldn't sync Apple Health. Try again."
      )) as HealthKitSyncResult;
      // Only a complete read moves the window on; otherwise the next sync re-reads it.
      if (heart && sleep && workouts && weight) writeLastSync(now.getTime());
      return res;
    })();
    try {
      return await inFlight;
    } finally {
      inFlight = null;
    }
  }

  /**
   * Sync when Apple Health is linked, this iPhone went through the explainer and permission
   * sheet, and the last sync is older than `minIntervalMs`. Never throws.
   */
  static async syncIfDue(connected: boolean, minIntervalMs = DEFAULT_MIN_INTERVAL_MS): Promise<void> {
    if (!connected || !this.isAvailable() || !isHealthKitDeviceAuthorized()) return;
    const last = readLastSync();
    if (last !== null && Date.now() - last < minIntervalMs) return;
    try {
      await this.syncRecentData();
    } catch (e) {
      reportError(e, 'health.syncIfDue');
    }
  }

  /** After unlinking: the next link starts with a fresh window and asks again. */
  static forgetSync(): void {
    forgetHealthKitDevice();
  }
}

/**
 * Link Apple Health. Call only after the user accepted the in-app explainer: shows iOS's
 * permission sheet (read only), records the link (POST /v1/healthkit/connect, which needs
 * health-data consent) and runs the first sync. Throws when the sheet or the link failed;
 * a failed first sync is returned as `syncError` (the link stands, the next open retries).
 */
export async function connectAppleHealth(): Promise<{ result: HealthKitSyncResult | null; syncError?: string }> {
  if (!HealthIntegration.isAvailable()) throw new Error('Apple Health is available in the iPhone app.');
  if (!(await HealthIntegration.requestPermissions())) {
    throw new Error("Couldn't open Apple Health permissions. Please try again.");
  }
  await api.post('/v1/healthkit/connect', { consent: true }, "Couldn't connect Apple Health. Please try again.");
  writeLastSync(null);
  setHealthKitDeviceAuthorized(true);
  try {
    return { result: await HealthIntegration.syncRecentData() };
  } catch (e) {
    return { result: null, syncError: e instanceof Error && e.message ? e.message : "Couldn't sync Apple Health yet." };
  }
}
