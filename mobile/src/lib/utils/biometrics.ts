/**
 * Astraphe AI Biometric Intelligence
 * Custom algorithms for Sleep and Recovery scoring
 */

import { format } from 'date-fns';

const STALE_AFTER_HOURS = 36;

export type BiometricsRow = Record<string, unknown>;

export type CurrentRecoveryState = {
  row: BiometricsRow | null;
  date: string | null;
  hasTodayRow: boolean;
  isStale: boolean;
  ageHours: number | null;
};

export function firstPositiveFiniteNumber(...candidates: unknown[]): number | null {
  for (const v of candidates) {
    if (typeof v === 'number' && Number.isFinite(v) && v > 0) return v;
    if (typeof v === 'string' && v.trim() !== '') {
      const n = Number(v);
      if (Number.isFinite(n) && n > 0) return n;
    }
  }
  return null;
}

function finiteRecoveryScore(row: BiometricsRow | null | undefined): number | null {
  if (!row) return null;
  // Number(null) is 0: a row with no recovery (e.g. only a weight saved in Personal
  // info or onboarding) used to count as "recovery 0" and showed a red 0% score.
  const v = row.recovery_score as unknown;
  if (v === null || v === undefined || (typeof v === 'string' && v.trim() === '')) return null;
  const n = Number(v);
  return Number.isFinite(n) ? n : null;
}

function rowWakeMs(row: BiometricsRow, timezoneOffsetMin: number): number | null {
  const wakeup = row.sleep_wakeup;
  if (typeof wakeup === 'string' && wakeup.trim() !== '') {
    const t = Date.parse(wakeup);
    if (Number.isFinite(t)) return t;
  }
  const dateStr = typeof row.date === 'string' ? row.date.slice(0, 10) : null;
  if (!dateStr) return null;
  const offset = timezoneOffsetMin ?? 0;
  // The athlete's local midnight as a UTC instant. Parsing without a zone used the
  // device's zone and then subtracted the athlete offset again (counted twice).
  const t = Date.parse(`${dateStr}T00:00:00Z`) - offset * 60_000;
  return Number.isFinite(t) ? t : null;
}

function latestRowWithRecovery(series: BiometricsRow[]): BiometricsRow | null {
  let best: BiometricsRow | null = null;
  let bestDate = '';
  for (const row of series) {
    if (finiteRecoveryScore(row) === null) continue;
    const d = typeof row.date === 'string' ? row.date.slice(0, 10) : '';
    if (!d || d < bestDate) continue;
    bestDate = d;
    best = row;
  }
  return best;
}

/**
 * Readiness-style score from a biometrics row (readiness first, then recovery).
 */
export function readinessScoreFromRow(row: BiometricsRow | null | undefined): number | null {
  if (!row) return null;
  return firstPositiveFiniteNumber(row.readiness_score, row.recovery_score);
}

/**
 * Resolves the biometrics row to treat as the athlete's *current* recovery state.
 * Prefers today's row when it has a finite recovery_score; otherwise carries forward
 * the most recent such row. Flags staleness so the UI doesn't present old data as live.
 */
export function currentRecoveryState(
  series: Array<BiometricsRow> | undefined,
  timezoneOffsetMin: number | null | undefined,
  now: Date = new Date()
): CurrentRecoveryState {
  const empty: CurrentRecoveryState = {
    row: null,
    date: null,
    hasTodayRow: false,
    isStale: false,
    ageHours: null
  };

  const rows = series ?? [];
  if (rows.length === 0) return empty;

  const offset = timezoneOffsetMin ?? 0;
  const deviceLocalToday = format(now, 'yyyy-MM-dd');

  const todayRow = rows.find(
    (r) => typeof r.date === 'string' && r.date.slice(0, 10) === deviceLocalToday
  );
  if (todayRow && finiteRecoveryScore(todayRow) !== null) {
    return {
      row: todayRow,
      date: deviceLocalToday,
      hasTodayRow: true,
      isStale: false,
      ageHours: 0
    };
  }

  const latest = latestRowWithRecovery(rows);
  if (!latest) return empty;

  const latestDate = typeof latest.date === 'string' ? latest.date.slice(0, 10) : null;
  const wakeMs = rowWakeMs(latest, offset);
  const ageHours =
    wakeMs !== null ? Math.max(0, (now.getTime() - wakeMs) / 3_600_000) : null;
  const isStale = ageHours !== null && ageHours > STALE_AFTER_HOURS;

  return {
    row: latest,
    date: latestDate,
    hasTodayRow: false,
    isStale,
    ageHours
  };
}

function shiftIsoDay(iso: string, days: number): string {
  const d = new Date(iso + 'T12:00:00');
  d.setDate(d.getDate() + days);
  return format(d, 'yyyy-MM-dd');
}

/** The day before an ISO day (yyyy-MM-dd). */
export function previousIsoDay(iso: string): string {
  return shiftIsoDay(iso, -1);
}

/**
 * How to name a recovery row's day next to today: "Today", "Yesterday" or "Mon 7 Dec".
 * Today and the Readiness page both name a carried-over score this way.
 */
export function recoveryDayLabel(date: string | null | undefined, todayIso: string): string {
  if (!date) return 'Yesterday';
  if (date === todayIso) return 'Today';
  if (date === shiftIsoDay(todayIso, -1)) return 'Yesterday';
  return format(new Date(date + 'T12:00:00'), 'EEE d MMM');
}

/**
 * Today's readiness isn't scored until last night's sleep syncs. When the current recovery
 * row is an earlier day's, pages show a waiting state and name that day's score with its date.
 */
export function waitingForSleep(state: CurrentRecoveryState): boolean {
  return !!state.row && !state.hasTodayRow;
}

export interface SleepData {
  durationMin: number;
  deepPct: number;
  remPct: number;
  lightPct: number;
  awakePct: number;
}

export interface RecoveryData {
  hrv: number;
  restingHr: number;
  sleepScore: number;
  hrvBaseline: number;
  rhrBaseline: number;
}

/**
 * Calculates a custom Astraphe AI Sleep Score (0-100)
 * Weights: 60% Duration, 40% Quality (REM + Deep)
 */
export function calculateSleepScore(data: SleepData): number {
  if (!data.durationMin) return 0;

  // 1. Duration Score (Goal: 8 hours / 480 mins)
  const durationScore = Math.min(100, (data.durationMin / 480) * 100);

  // 2. Quality Score (Goal: REM + Deep >= 45% of total)
  const qualityPct = (data.remPct || 0) + (data.deepPct || 0);
  const qualityScore = Math.min(100, (qualityPct / 45) * 100);

  return Math.round((durationScore * 0.6) + (qualityScore * 0.4));
}

/**
 * Resolve display weight (kg): newest in loaded biometrics series, then
 * profile.latest_weight_kg (full history from API), then athletes.weight_kg.
 */
export function latestWeightKg(
  series: Array<{ weight_kg?: unknown }> | null | undefined,
  profileWeightKg: unknown,
  latestWeightKgFromProfile?: unknown
): number | null {
  const rows = series ?? [];
  for (let i = rows.length - 1; i >= 0; i--) {
    const w = Number(rows[i]?.weight_kg);
    if (Number.isFinite(w) && w > 0) return w;
  }
  const fromBiometrics = Number(latestWeightKgFromProfile);
  if (Number.isFinite(fromBiometrics) && fromBiometrics > 0) return fromBiometrics;
  const profile = Number(profileWeightKg);
  if (Number.isFinite(profile) && profile > 0) return profile;
  return null;
}

/**
 * Calculates a custom Astraphe AI Recovery Score (0-100)
 * Weights: 45% HRV, 25% RHR, 30% Sleep
 */
export function calculateRecoveryScore(data: RecoveryData): number {
  // 1. HRV Score (Relative to baseline)
  // Higher is better. 100 points if HRV >= Baseline + 10%
  const hrvRatio = data.hrv / (data.hrvBaseline || 50);
  const hrvScore = Math.min(100, Math.max(0, hrvRatio * 75)); // Scaled conservative

  // 2. RHR Score (Relative to baseline)
  // Lower is better. 100 points if RHR <= Baseline - 5%
  const rhrDiff = (data.rhrBaseline || 60) - data.restingHr;
  const rhrScore = Math.min(100, Math.max(0, 50 + (rhrDiff * 5))); // 50 is baseline, +/- 5 points per bpm

  // 3. Sleep contribution
  const sleepContrib = data.sleepScore;

  return Math.round((hrvScore * 0.45) + (rhrScore * 0.25) + (sleepContrib * 0.3));
}

type BiometricsPage = {
  series?: BiometricsRow[];
  hrvData?: unknown[];
  sleepData?: unknown[];
  sleepScores?: unknown[];
  page?: Record<string, unknown> | null;
  [key: string]: unknown;
};

/**
 * A refresh of the newest biometrics page, laid over what's loaded: rows older than the fresh
 * page (loaded by paging back) stay, along with the older page's cursor, so a refresh doesn't
 * drop history the user already scrolled to.
 */
export function mergeBiometricsRefresh(existing: BiometricsPage | null | undefined, fresh: BiometricsPage): BiometricsPage {
  const freshSeries = Array.isArray(fresh?.series) ? fresh.series : [];
  const oldSeries = Array.isArray(existing?.series) ? existing.series : [];
  const freshStart = fresh?.page?.start_date;
  const boundary =
    typeof freshStart === 'string' && freshStart
      ? freshStart
      : freshSeries.reduce<string | null>((m, r) => {
          const d = String(r?.date ?? '');
          return d && (!m || d < m) ? d : m;
        }, null);
  if (!boundary) return fresh;
  const older = oldSeries.filter((r) => {
    const d = String(r?.date ?? '');
    return d && d < boundary;
  });
  if (!older.length) return fresh;

  // The same per-day arrays the API builds from its rows.
  const olderHrv = older.filter((r) => r?.hrv_rmssd).map((r) => r.hrv_rmssd);
  const olderSleep = older.filter((r) => r?.sleep_duration_min).map((r) => Number(r.sleep_duration_min) / 60);
  const olderScores = older.map((r) => r?.sleep_score || 0);
  const oldPage = existing?.page ?? {};
  return {
    ...fresh,
    series: [...older, ...freshSeries],
    hrvData: [...olderHrv, ...(fresh.hrvData ?? [])],
    sleepData: [...olderSleep, ...(fresh.sleepData ?? [])],
    sleepScores: [...olderScores, ...(fresh.sleepScores ?? [])],
    page: {
      ...(fresh.page ?? {}),
      start_date: oldPage.start_date ?? older[0]?.date ?? null,
      has_more: oldPage.has_more ?? false,
      next_before: oldPage.next_before ?? null
    }
  };
}
