/**
 * Session RPE (rate of perceived exertion, 1–10 on Borg's CR10 scale): how hard the whole
 * session felt. Logged on every activity; the backend turns it into muscular strain
 * (RPE x time x sport), and never into TSS.
 */
import { workoutEffort } from './manualWorkout';

/** CR10 words for each whole step, 1–10. */
export const RPE_LABELS: Record<number, string> = {
  1: 'Very easy',
  2: 'Easy',
  3: 'Moderate',
  4: 'Somewhat hard',
  5: 'Hard',
  6: 'Hard',
  7: 'Very hard',
  8: 'Very hard',
  9: 'Near max',
  10: 'Max'
};

export const RPE_VALUES = [1, 2, 3, 4, 5, 6, 7, 8, 9, 10] as const;

/** CR10 word for a value (rounded to the nearest step), or '' when out of range. */
export function rpeLabel(v: number | null | undefined): string {
  if (v == null || !Number.isFinite(v)) return '';
  const step = Math.min(10, Math.max(1, Math.round(v)));
  return v >= 1 && v <= 10 ? RPE_LABELS[step] : '';
}

/** "7" or "6.5": one decimal at most, none when whole. */
export function formatRpe(v: number): string {
  const r = Math.round(v * 10) / 10;
  return Number.isInteger(r) ? String(r) : r.toFixed(1);
}

/** "RPE 7 · Very hard", or null when the workout has none. */
export function rpeSummary(w: Record<string, any> | null | undefined): string | null {
  const v = workoutEffort(w);
  return v == null ? null : `RPE ${formatRpe(v)} · ${rpeLabel(v)}`;
}

const VENDOR_NAMES: Record<string, string> = {
  strava: 'Strava',
  garmin: 'Garmin',
  intervals_icu: 'Intervals.icu',
  whoop: 'WHOOP'
};

/** Where a stored RPE came from, when it wasn't the athlete: "from Strava", "from your coach". */
export function rpeSourceNote(w: Record<string, any> | null | undefined): string | null {
  const src = w?.rpe_source;
  if (src === 'coach') return 'from your coach';
  if (src !== 'vendor') return null;
  const key = String(w?.primary_source ?? w?.source ?? '').toLowerCase();
  if (VENDOR_NAMES[key]) return `from ${VENDOR_NAMES[key]}`;
  if (w?.strava_activity_id) return 'from Strava';
  if (w?.garmin_activity_id) return 'from Garmin';
  return 'from your device';
}

/** The RPE to send: whole or one decimal in 1–10, else null (clears it). */
export function normalizeRpe(v: unknown): number | null {
  if (v === null || v === undefined || v === '') return null;
  const n = Number(v);
  if (!Number.isFinite(n) || n < 1 || n > 10) return null;
  return Math.round(n * 10) / 10;
}
