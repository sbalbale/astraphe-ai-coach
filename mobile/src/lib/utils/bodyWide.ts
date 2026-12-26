/**
 * Pure helpers for the wide (tablet / desktop) Body view: Recovery, Sleep and Strain
 * on one screen (design: WBody). Data comes from the biometrics series and workouts
 * the Body pages already load; nothing here fetches.
 */
import { format, parseISO, subDays } from 'date-fns';
import { localDay } from './localDay';
import { workoutDurationSecs } from './workoutDuration';

type Row = Record<string, any> | null | undefined;

export function finite(v: unknown): number | null {
  if (v === null || v === undefined || v === '') return null;
  const n = Number(v);
  return Number.isFinite(n) ? n : null;
}

function positive(v: unknown): number | null {
  const n = finite(v);
  return n !== null && n > 0 ? n : null;
}

/** "Sun → Mon 2 Nov": the night that ends on the given wake day. */
export function nightWindowLabel(day: string): string {
  const wake = parseISO(day);
  if (Number.isNaN(wake.getTime())) return '';
  return `${format(subDays(wake, 1), 'EEE')} → ${format(wake, 'EEE d MMM')}`;
}

const SOURCE_NAMES: Record<string, string> = {
  whoop: 'WHOOP',
  garmin: 'Garmin',
  intervals_icu: 'Intervals.icu',
  healthkit: 'Apple Health',
  apple_health: 'Apple Health',
  manual: 'Manual',
  strava: 'Strava'
};

/**
 * Devices behind a day's row ("WHOOP + Garmin"), from `metric_sources` (field → source)
 * and `hrv_source`. Astraphe-computed scores aren't a device, so they're skipped.
 */
export function sourcesLabel(row: Row): string {
  const found: string[] = [];
  const add = (raw: unknown) => {
    if (typeof raw !== 'string') return;
    const key = raw.trim().toLowerCase();
    if (!key || key.startsWith('astraphe')) return;
    const name = SOURCE_NAMES[key] ?? key.charAt(0).toUpperCase() + key.slice(1).replace(/_/g, ' ');
    if (!found.includes(name)) found.push(name);
  };
  const ms = row?.metric_sources;
  if (ms && typeof ms === 'object') for (const v of Object.values(ms)) add(v);
  add(row?.hrv_source);
  return found.join(' + ');
}

/** Wide header eyebrow: "SUN → MON 2 NOV · WHOOP + GARMIN". */
export function bodyEyebrow(day: string, row: Row): string {
  return [nightWindowLabel(day), sourcesLabel(row)].filter(Boolean).join(' · ');
}

/** Mean of the `days` values before `day` (the day itself excluded), ignoring gaps and zeros. */
export function baselineBefore(series: Row[] | undefined, day: string, field: string, days = 7): number | null {
  if (!series?.length) return null;
  const end = parseISO(day);
  if (Number.isNaN(end.getTime())) return null;
  const startStr = format(subDays(end, days), 'yyyy-MM-dd');
  const vals = series
    .filter((r) => typeof r?.date === 'string' && r.date >= startStr && r.date < day)
    .map((r) => finite(r?.[field]))
    .filter((v): v is number => v !== null && v !== 0);
  return vals.length ? vals.reduce((a, b) => a + b, 0) / vals.length : null;
}

/** Saturation constant of the strain scale (backend STRAIN_SATURATION_CONSTANT). */
const STRAIN_K = 150;
/** Strain score <-> the raw load behind it: score = 100 * (1 - e^(-load / K)). */
const loadOf = (score: number) => -STRAIN_K * Math.log(1 - Math.min(score, 99.5) / 100);
const scoreOf = (load: number) => 100 * (1 - Math.exp(-load / STRAIN_K));
/** All-day load below this (~0.5 strain) is rounding noise in the stored scores. */
const ACTIVITY_NOISE_LOAD = 1;

/**
 * The raw strain loads on a workout or a day's row (backend `strain_load_cv` /
 * `strain_load_nm`): heart-rate zone load, and muscular load from session effort (RPE)
 * x time x sport. Null when the row predates the split.
 */
export function strainLoads(row: Row): { cv: number; nm: number } | null {
  const cv = finite(row?.strain_load_cv);
  const nm = finite(row?.strain_load_nm);
  if (cv === null && nm === null) return null;
  const c = Math.max(0, cv ?? 0);
  const n = Math.max(0, nm ?? 0);
  return c + n > 0 ? { cv: c, nm: n } : null;
}

/** A workout's share of daily strain: its own strain score, else its loads, else TSS scaled so 150 TSS = 100. */
export function workoutStrainContribution(w: Record<string, any>): number {
  const s = positive(w?.strain_score);
  if (s !== null) return s;
  const loads = strainLoads(w);
  if (loads) return scoreOf(loads.cv + loads.nm);
  const tss = positive(w?.tss);
  return tss !== null ? (tss / 150) * 100 : 0;
}

/** A strain value split into heart rate and muscular parts (integers adding up to `score`). */
export type StrainSplit = { score: number; cardio: number; muscular: number };

/** Splits `score` in proportion to the muscular part of `load`; the rest is heart rate. */
function splitScore(score: number, load: number, nmLoad: number): StrainSplit {
  const muscular = load > 0 ? Math.min(score, Math.max(0, Math.round((score * Math.min(nmLoad, load)) / load))) : 0;
  return { score, cardio: score - muscular, muscular };
}

/** One workout's strain, rounded, split into heart rate and muscular (all heart rate without loads). */
export function workoutStrainSplit(w: Record<string, any>): StrainSplit {
  const score = Math.round(workoutStrainContribution(w));
  const loads = strainLoads(w);
  return loads ? splitScore(score, loads.cv + loads.nm, loads.nm) : { score, cardio: score, muscular: 0 };
}

export type DayStrain = {
  score: number;
  /**
   * Each workout's share of the day's score (they and `activity` add up to `score`), with
   * that share split into heart rate and muscular.
   */
  workouts: { workout: Record<string, any>; value: number; cardio: number; muscular: number }[];
  /** The share from all-day activity outside workouts (0 when the score is workout-only). */
  activity: number;
  /** The score split into heart rate (workout zones and all-day activity) and muscular load; they add up to `score`. */
  cardio: number;
  muscular: number;
  /** Whether any row carried the stored loads; without them the split is a guess (all heart rate). */
  hasLoads: boolean;
};

/**
 * The day's strain and what built it. Strain saturates, so the workouts' own scores can't
 * be added (two sessions of 16 and 33 make 47, not 49), and doing so hid the all-day part
 * whenever they over-added. Instead each part's raw load is recovered from its score, the
 * day is the stored day strain (workouts + all-day heart rate, backend day_strain) or the
 * workouts' combined load if that's higher (not refreshed yet), and the day's score is
 * split in proportion to load: workouts, then all-day activity, adding up to the score.
 * Heart rate against muscular is split the same way, from the stored loads; all-day
 * activity counts as heart rate, and rows without loads count as heart rate only.
 */
export function dayStrain(bio: Row, workouts: Record<string, any>[]): DayStrain {
  const parts0 = workouts.map((w) => {
    const load = loadOf(workoutStrainContribution(w));
    const l = strainLoads(w);
    return { load, nm: l ? (load * l.nm) / (l.cv + l.nm) : 0 };
  });
  const workoutLoad = parts0.reduce((a, p) => a + p.load, 0);
  const workoutNm = parts0.reduce((a, p) => a + p.nm, 0);

  const bioLoads = strainLoads(bio);
  const bioStrain = positive(bio?.strain_score);
  const bioLoad = bioStrain !== null ? loadOf(bioStrain) : bioLoads ? bioLoads.cv + bioLoads.nm : 0;
  const dayLoad = Math.max(bioLoad, workoutLoad);
  const score = Math.round(scoreOf(dayLoad));
  const activityLoad = dayLoad - workoutLoad > ACTIVITY_NOISE_LOAD ? dayLoad - workoutLoad : 0;
  const total = workoutLoad + activityLoad;
  const share = (load: number) => (total > 0 ? Math.round((score * load) / total) : 0);
  const parts = workouts.map((workout, i) => {
    const value = share(parts0[i].load);
    const { cardio, muscular } = splitScore(value, parts0[i].load, parts0[i].nm);
    return { workout, value, cardio, muscular };
  });
  const listed = parts.reduce((a, p) => a + p.value, 0);
  // The remainder after rounding, so the parts always add up to the score.
  const activity = activityLoad > 0 ? Math.max(0, score - listed) : 0;
  // Muscular load: the day row's own while it's current, else the workouts'.
  const dayNm = bioLoads && bioLoad >= workoutLoad ? (bioLoad * bioLoads.nm) / (bioLoads.cv + bioLoads.nm) : workoutNm;
  const { cardio, muscular } = splitScore(score, total, dayNm);
  const hasLoads = bioLoads !== null || workouts.some((w) => strainLoads(w) !== null);
  return { score, workouts: parts, activity, cardio, muscular, hasLoads };
}

/**
 * "50 on its own" when a workout's own strain (the number on its detail page) differs from what
 * it adds to the day. Strain saturates, so a workout's share of a day with other load is smaller
 * than its standalone score; without this note the two read as a mismatch. Null when they agree.
 */
export function ownStrainNote(part: { workout: Record<string, any>; value: number }): string | null {
  const own = workoutStrainSplit(part.workout).score;
  return own > 0 && own !== part.value ? `${own} on its own` : null;
}

/**
 * Workouts that started on `day` (device-local day). Pass `byDay` (e.g. the store's memoized
 * `workoutsByLocalDay`, built from the same list) to look the day up instead of re-parsing
 * every workout's start time.
 */
export function workoutsOn(
  workouts: Record<string, any>[] | undefined,
  day: string,
  byDay?: ReadonlyMap<string, Record<string, any>[]>
): Record<string, any>[] {
  if (byDay) return byDay.get(day) ?? [];
  return (workouts ?? []).filter((w) => localDay(w?.started_at) === day);
}

export function formatMinutes(mins: number | null | undefined): string {
  const n = finite(mins);
  if (n === null) return '--';
  const m = Math.max(0, Math.round(n));
  return `${Math.floor(m / 60)}h ${m % 60}m`;
}

/** "1h 25m · 148 bpm avg · 92 TSS" for a strain contributor row. */
export function workoutMeta(w: Record<string, any>): string {
  const secs = workoutDurationSecs(w);
  const parts: string[] = [];
  if (secs) parts.push(secs >= 3600 ? formatMinutes(secs / 60) : `${Math.round(secs / 60)}m`);
  const hr = positive(w?.avg_hr);
  if (hr !== null) parts.push(`${Math.round(hr)} bpm avg`);
  const tss = positive(w?.tss);
  if (tss !== null) parts.push(`${Math.round(tss)} TSS`);
  return parts.join(' · ');
}

/**
 * One sentence on why a day's recovery landed where it did, from that day's own numbers
 * against the 7 days before it. Null when there's nothing to say.
 */
export function recoveryWhy(series: Row[] | undefined, day: string): string | null {
  const row = (series ?? []).find((r) => r?.date === day);
  if (!row) return null;
  const parts: string[] = [];
  const hrv = positive(row.hrv_rmssd);
  const hrvBase = baselineBefore(series, day, 'hrv_rmssd');
  if (hrv !== null && hrvBase !== null) {
    const pct = Math.round(((hrv - hrvBase) / hrvBase) * 100);
    parts.push(Math.abs(pct) < 3 ? 'HRV at your 7-day baseline' : `HRV ${Math.abs(pct)}% ${pct > 0 ? 'above' : 'below'} your 7-day baseline`);
  }
  const rhr = positive(row.resting_hr);
  const rhrBase = baselineBefore(series, day, 'resting_hr');
  if (rhr !== null && rhrBase !== null) {
    const d = Math.round(rhr - rhrBase);
    parts.push(d === 0 ? 'resting HR steady' : `resting HR ${Math.abs(d)} bpm ${d > 0 ? 'higher' : 'lower'}`);
  }
  const sleep = positive(row.sleep_duration_min);
  if (sleep !== null) parts.push(`${formatMinutes(sleep)} asleep`);
  if (!parts.length) return null;
  const s = parts.join(', ');
  return s.charAt(0).toUpperCase() + s.slice(1) + '.';
}

/** Round-hour ticks every `stepH` hours between two timestamps, as 0–100 % positions. */
export function hourTicks(startMs: number, endMs: number, stepH = 2, hour12 = false): { pct: number; label: string }[] {
  if (!Number.isFinite(startMs) || !Number.isFinite(endMs) || endMs <= startMs) return [];
  const t = new Date(startMs);
  t.setMinutes(0, 0, 0);
  if (t.getTime() < startMs) t.setHours(t.getHours() + 1);
  while (t.getHours() % stepH !== 0) t.setHours(t.getHours() + 1);
  const out: { pct: number; label: string }[] = [];
  for (; t.getTime() <= endMs; t.setHours(t.getHours() + stepH)) {
    out.push({
      pct: Math.round(((t.getTime() - startMs) / (endMs - startMs)) * 1000) / 10,
      label: format(t, hour12 ? 'h a' : 'HH:mm')
    });
  }
  return out;
}
