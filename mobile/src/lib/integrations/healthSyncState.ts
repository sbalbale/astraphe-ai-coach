/**
 * Apple Health state kept on this device. Kept apart from health.ts so the connections
 * page and sign-out can use it without loading the HealthKit plugin.
 *
 * - last sync (ms): the next sync reads only what's new.
 * - device-authorized: this iPhone showed Astraphe AI's explainer and iOS's permission sheet
 *   for the signed-in account. The link itself is per account (another iPhone can have
 *   linked it); this device only reads Apple Health once it has been through that flow.
 */
import { Capacitor } from '@capacitor/core';

export const HEALTHKIT_LAST_SYNC_KEY = 'astraphe.healthkit.lastSync';
export const HEALTHKIT_DEVICE_KEY = 'astraphe.healthkit.deviceAuthorized';

/** Apple Health exists only in the iOS app. */
export function isHealthKitAvailable(): boolean {
  return Capacitor.isNativePlatform() && Capacitor.getPlatform() === 'ios';
}

function get(key: string): string | null {
  try {
    return localStorage.getItem(key);
  } catch {
    return null;
  }
}

function set(key: string, value: string | null): void {
  try {
    if (value === null) localStorage.removeItem(key);
    else localStorage.setItem(key, value);
  } catch {
    /* storage unavailable: the next sync reads a longer window / asks again */
  }
}

export function readHealthKitLastSync(): number | null {
  const v = Number(get(HEALTHKIT_LAST_SYNC_KEY));
  return Number.isFinite(v) && v > 0 ? v : null;
}

export function writeHealthKitLastSync(ms: number | null): void {
  set(HEALTHKIT_LAST_SYNC_KEY, ms === null ? null : String(ms));
}

export function isHealthKitDeviceAuthorized(): boolean {
  return get(HEALTHKIT_DEVICE_KEY) === '1';
}

export function setHealthKitDeviceAuthorized(on: boolean): void {
  set(HEALTHKIT_DEVICE_KEY, on ? '1' : null);
}

/** Unlink / another account signed in: forget the sync window and this device's grant. */
export function forgetHealthKitDevice(): void {
  writeHealthKitLastSync(null);
  setHealthKitDeviceAuthorized(false);
}
