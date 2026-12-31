/**
 * When Apple Health last synced on this device (ms), so the next sync reads only what's new.
 * Kept apart from health.ts so clearing it on sign-out doesn't load the HealthKit plugin.
 */
export const HEALTHKIT_LAST_SYNC_KEY = 'astraphe.healthkit.lastSync';

export function readHealthKitLastSync(): number | null {
  try {
    const v = Number(localStorage.getItem(HEALTHKIT_LAST_SYNC_KEY));
    return Number.isFinite(v) && v > 0 ? v : null;
  } catch {
    return null;
  }
}

export function writeHealthKitLastSync(ms: number | null): void {
  try {
    if (ms === null) localStorage.removeItem(HEALTHKIT_LAST_SYNC_KEY);
    else localStorage.setItem(HEALTHKIT_LAST_SYNC_KEY, String(ms));
  } catch {
    /* storage unavailable: the next sync just reads a longer window */
  }
}
