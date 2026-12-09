/**
 * Display helpers for the Training log (phone list/detail and the wide master–detail).
 * Workouts are API rows (`/v1/workouts`), so fields are read defensively.
 */
import { format, addDays } from 'date-fns';
import { formatWorkoutDistance, workoutDistanceParts, type Units as MeasurementUnits } from '$lib/utils/units';
import type { UiIconName } from '$lib/components/ui/UiIcon.svelte';
import { workoutEffort } from '$lib/utils/manualWorkout';
import { workoutDurationSecs } from '$lib/utils/workoutDuration';

type W = Record<string, any> | null | undefined;

export function getWorkoutLabel(type: string | null | undefined): string {
  const t = type?.toLowerCase();
  if (t === 'strength_training' || t === 'strength' || t === 'gym') return 'Strength';
  if (t === 'mobility') return 'Mobility';
  if (t === 'other') return 'Other';
  return t ? t.charAt(0).toUpperCase() + t.slice(1) : 'Workout';
}

export function getDurationSecs(w: W): number {
  const direct = w?.duration_secs ?? w?.duration_seconds;
  if (direct != null && Number.isFinite(Number(direct))) return Math.max(0, Math.floor(Number(direct)));
  const start = w?.started_at ? new Date(w.started_at) : null;
  const end = w?.ended_at ? new Date(w.ended_at) : null;
  if (!start || !end) return 0;
  const ms = end.getTime() - start.getTime();
  if (!Number.isFinite(ms)) return 0;
  return Math.max(0, Math.floor(ms / 1000));
}

export function formatAvgPower(w: W): string {
  const raw = w?.avg_power_w ?? w?.average_watts;
  if (raw == null) return '--';
  const watts = Number(raw);
  return Number.isFinite(watts) ? String(Math.round(watts)) : '--';
}

export function formatMMSS(totalSeconds: number): string {
  const s = Math.max(0, Math.floor(totalSeconds || 0));
  return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, '0')}`;
}

/** Z1–Z5 percentages (null where missing). */
export function getHrZonePcts(w: W): Array<number | null> {
  return [w?.hr_zone_1_pct, w?.hr_zone_2_pct, w?.hr_zone_3_pct, w?.hr_zone_4_pct, w?.hr_zone_5_pct].map((v) =>
    v == null ? null : Number(v)
  );
}

/** Display order Z5 (top) → Z1 (bottom). */
export function getHrZonePctsTopDown(w: W): Array<number | null> {
  return getHrZonePcts(w).slice().reverse();
}

export function hasAnyHrZone(w: W): boolean {
  return getHrZonePcts(w).some((v) => v != null);
}

const SPORT_GLYPHS: Record<string, string> = {
  bike: 'Bike', cycling: 'Bike', ride: 'Bike', run: 'Run', running: 'Run', swim: 'Swim', swimming: 'Swim',
  strength: 'Gym', strength_training: 'Gym', gym: 'Gym', row: 'Row', rowing: 'Row', mobility: 'Mob'
};

export function sportGlyph(sport: string | null | undefined): string {
  return SPORT_GLYPHS[String(sport ?? '').toLowerCase()] ?? 'Other';
}

const GLYPH_ICONS: Record<string, UiIconName> = {
  Bike: 'bike', Run: 'run', Swim: 'swim', Row: 'row', Gym: 'strength', Mob: 'mobility'
};

/** Line icon for a sport in the training lists (generic pulse for anything else). */
export function sportIcon(sport: string | null | undefined): UiIconName {
  return GLYPH_ICONS[sportGlyph(sport)] ?? 'pulse';
}

/** "1h 05m" / "42m". */
export function formatHoursMinutes(secs: number): string {
  // Round to whole minutes first, so 1h 59m 30s reads "2h 00m", not "1h 60m".
  const total = Math.round(Math.max(0, Number(secs) || 0) / 60);
  const h = Math.floor(total / 60);
  const m = total % 60;
  return h > 0 ? `${h}h ${String(m).padStart(2, '0')}m` : `${m}m`;
}

/**
 * The free tier's one-line analysis. "Recovery tonight" only for a hard session from today or
 * yesterday; strength and mobility get their own line (heart-rate load reads them poorly).
 */
export function freeAnalysisText(w: W, now: Date = new Date()): string {
  const tss = Math.round(Number(w?.tss) || 0);
  const lead = `This session added ${tss} TSS to your acute load.`;
  const sport = String(w?.sport ?? '').toLowerCase();
  if (['strength', 'gym', 'weights', 'weight_training'].includes(sport)) {
    return `${lead} Heart rate understates strength work, so judge recovery by how your muscles feel.`;
  }
  if (['mobility', 'yoga'].includes(sport)) return `${lead} Light work that helps recovery.`;
  if (tss <= 80) return `${lead} A good aerobic contribution.`;
  const d = w?.started_at ? new Date(w.started_at) : null;
  const dayMs = 86_400_000;
  const startOfToday = new Date(now.getFullYear(), now.getMonth(), now.getDate()).getTime();
  const recent = d != null && !Number.isNaN(d.getTime()) && d.getTime() >= startOfToday - dayMs;
  return `${lead} ${recent ? 'Make recovery a priority tonight.' : 'A big session for that week.'}`;
}

/** Start to end in seconds (elapsed time, pauses included), or null without both ends. */
export function elapsedSecs(w: W): number | null {
  const start = w?.started_at ? Date.parse(w.started_at) : NaN;
  const end = w?.ended_at ? Date.parse(w.ended_at) : NaN;
  return Number.isFinite(start) && Number.isFinite(end) && end > start ? Math.floor((end - start) / 1000) : null;
}

/** The last sample time (s) of a workout's stored streams (the charts' elapsed time), or null. */
export function streamEndSecs(streams: { time_series?: { time?: unknown } } | null | undefined): number | null {
  const t = streams?.time_series?.time;
  if (!Array.isArray(t) || t.length < 2) return null;
  const last = Number(t[t.length - 1]);
  return Number.isFinite(last) && last > 0 ? last : null;
}

/**
 * The Duration tile's label: "Moving time" when the stored duration is a minute or more shorter
 * than the elapsed time (start to end, or the stream's last sample, which the charts run on),
 * so the header and the charts' time axis are told apart; else "Duration".
 */
export function durationTileLabel(w: W, streamEnd: number | null = null): string {
  const moving = Number(w?.duration_secs ?? w?.duration_seconds);
  const elapsed = Math.max(elapsedSecs(w) ?? 0, streamEnd ?? 0);
  return Number.isFinite(moving) && moving > 0 && elapsed - moving >= 60 ? 'Moving time' : 'Duration';
}

/** A chart time-axis label in minutes: "44m", and "1h40" from an hour (never rounded up). */
export function axisMinuteLabel(minutes: number): string {
  const m = Math.max(0, Math.round(Number(minutes) || 0));
  return m < 60 ? `${m}m` : `${Math.floor(m / 60)}h${String(m % 60).padStart(2, '0')}`;
}

/** Duration stat tile: "0:57" + "h", rounded to the minute like the list row ("57m"). */
export function durationTile(secs: number): { v: string; unit?: string } {
  const total = Math.round(Math.max(0, Number(secs) || 0) / 60);
  if (total <= 0) return { v: '--' };
  return { v: `${Math.floor(total / 60)}:${String(total % 60).padStart(2, '0')}`, unit: 'h' };
}

/** List row meta: "Mon 2 Nov · 1h 25m · 44.2 km · 244 W NP". */
export function activityMeta(w: W, units: MeasurementUnits): string {
  const parts: string[] = [];
  const d = w?.started_at ? new Date(w.started_at) : null;
  if (d && !Number.isNaN(d.getTime())) parts.push(format(d, 'EEE d MMM'));
  const secs = getDurationSecs(w);
  if (secs > 0) parts.push(formatHoursMinutes(secs));
  const meters = Number(w?.distance_m) || 0;
  if (meters > 0) {
    // Swims (yd / m, then mi / km) and rows (m) read the same as the workout detail; the rest km / mi.
    const sport = String(w?.sport ?? '').toLowerCase();
    if (['swim', 'swimming', 'row', 'rowing'].includes(sport)) parts.push(formatWorkoutDistance(meters, units, sport));
    else parts.push(units === 'imperial' ? `${(meters / 1609.344).toFixed(1)} mi` : `${(meters / 1000).toFixed(1)} km`);
  }
  const np = Number(w?.norm_power_w) || 0;
  if (np > 0) parts.push(`${np} W NP`);
  return parts.join(' · ');
}

/** Positive rounded number, else null (TSS / strain on rows). */
export function positiveRounded(v: unknown): number | null {
  const n = Number(v);
  return Number.isFinite(n) && n > 0 ? Math.round(n) : null;
}

/** Wide list eyebrow: "1 – 7 Nov · This week" / "25 Oct – 31 Oct". */
export function weekEyebrow(weekStart: Date, isCurrentWeek: boolean): string {
  const end = addDays(weekStart, 6);
  const range =
    format(weekStart, 'MMM') === format(end, 'MMM')
      ? `${format(weekStart, 'd')} – ${format(end, 'd MMM')}`
      : `${format(weekStart, 'd MMM')} – ${format(end, 'd MMM')}`;
  return `${range}${isCurrentWeek ? ' · This week' : ''}`;
}

// --- Splits table cells (units live in the column header, not the cell) ---

export function splitTime(secs: number): string {
  const t = Math.max(0, Math.round(Number(secs) || 0));
  const h = Math.floor(t / 3600);
  const m = Math.floor((t % 3600) / 60);
  const ss = String(t % 60).padStart(2, '0');
  return h > 0 ? `${h}:${String(m).padStart(2, '0')}:${ss}` : `${m}:${ss}`;
}

/** Distance unit of the splits table's Dist column: rows in metres, swims in m / yd, else km / mi. */
function splitDistanceUnit(units: MeasurementUnits, sport = ''): 'm' | 'yd' | 'km' | 'mi' {
  const s = sport.toLowerCase();
  if (s === 'row' || s === 'rowing') return 'm';
  if (s === 'swim' || s === 'swimming') return units === 'imperial' ? 'yd' : 'm';
  return units === 'imperial' ? 'mi' : 'km';
}

export function splitDistance(meters: number, units: MeasurementUnits, sport = ''): string {
  const m = Number(meters) || 0;
  if (m <= 0) return '—';
  switch (splitDistanceUnit(units, sport)) {
    case 'm':
      return String(Math.round(m));
    case 'yd':
      return String(Math.round(m / 0.9144));
    case 'mi':
      return (m / 1609.344).toFixed(m < 1000 ? 2 : 1);
    default:
      return (m / 1000).toFixed(m < 1000 ? 2 : 1);
  }
}

/**
 * Column headers for the splits table, with their units, since the cells carry none:
 * "Dist (m)", "Pace (/500m)", "Speed (km/h)".
 */
export function splitColumnLabels(
  units: MeasurementUnits,
  sport = ''
): { distance: string; rate: string; usePace: boolean } {
  const s = sport.toLowerCase();
  const row = s === 'row' || s === 'rowing';
  const swim = s === 'swim' || s === 'swimming';
  const usePace = row || swim || s === 'run' || s === 'running';
  const imperial = units === 'imperial';
  const rateUnit = row
    ? '/500m'
    : swim
      ? imperial ? '/100yd' : '/100m'
      : usePace ? (imperial ? '/mi' : '/km') : imperial ? 'mph' : 'km/h';
  return {
    distance: `Dist (${splitDistanceUnit(units, sport)})`,
    rate: `${usePace ? 'Pace' : 'Speed'} (${rateUnit})`,
    usePace,
  };
}

/** Swim split pace: seconds per 100 yd (imperial) or 100 m, null without distance or time. */
export function splitSwimPace(r: { distance?: number | null; elapsed_time?: number | null }, units: MeasurementUnits): number | null {
  const m = Number(r?.distance);
  const t = Number(r?.elapsed_time);
  if (!(m > 0) || !(t > 0)) return null;
  const per = units === 'imperial' ? 91.44 : 100;
  return (t / m) * per;
}

export function splitPace(secs: number | null): string {
  const p = Number(secs);
  if (!Number.isFinite(p) || p <= 0) return '—';
  const s = Math.round(p); // whole seconds first: 299.6 s is "5:00", not "4:60"
  return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, '0')}`;
}

export function splitSpeed(r: any, units: MeasurementUnits): string {
  const v =
    Number(r?.average_speed) > 0
      ? Number(r.average_speed)
      : Number(r?.distance) > 0 && Number(r?.elapsed_time) > 0
        ? Number(r.distance) / Number(r.elapsed_time)
        : 0;
  if (v <= 0) return '—';
  return (units === 'imperial' ? v * 2.23694 : v * 3.6).toFixed(1);
}

type StreamsLike = { time_series?: Record<string, unknown[] | undefined>; resolution_seconds?: number } | null | undefined;

/** Stored stream channels, e.g. ["Heart rate", "Power", "GPS"]. */
export function streamChannels(streams: StreamsLike): string[] {
  const ts = streams?.time_series ?? {};
  const has = (k: string) => Array.isArray(ts[k]) && (ts[k] as unknown[]).length > 1;
  const out: string[] = [];
  if (has('heartrate')) out.push('Heart rate');
  if (has('watts')) out.push('Power');
  if (has('cadence')) out.push('Cadence');
  if (has('velocity_smooth')) out.push('Speed');
  if (has('altitude')) out.push('Elevation');
  if (has('latlng')) out.push('GPS');
  return out;
}

/** "1 s" / "5 s" sample interval, or null when unknown. */
export function sampleRateLabel(streams: StreamsLike): string | null {
  const r = Number(streams?.resolution_seconds);
  return Number.isFinite(r) && r > 0 ? `${r < 1 ? r.toFixed(1) : Math.round(r)} s` : null;
}

// --- Manual workouts ---

/**
 * Figures for a workout logged by hand: everything the Log form takes (duration,
 * distance, avg / max HR, power, effort) plus the estimated TSS. Missing ones are left out,
 * except duration and TSS, which always show.
 */
export type FigureTile = { k: string; v: string; unit?: string };

export function manualWorkoutTiles(w: W, units: MeasurementUnits): FigureTile[] {
  const secs = workoutDurationSecs(w);
  let duration = '--';
  if (secs != null && secs > 0) {
    const h = Math.floor(secs / 3600);
    const m = Math.round((secs % 3600) / 60);
    duration = h > 0 ? `${h}h ${String(m).padStart(2, '0')}m` : `${m}m`;
  }
  const tiles: FigureTile[] = [{ k: 'Duration', v: duration }];
  const meters = Number(w?.distance_m);
  if (Number.isFinite(meters) && meters > 0) {
    const d = workoutDistanceParts(meters, units, w?.sport ?? '');
    tiles.push({ k: 'Distance', v: d.value, unit: d.unit });
  }
  const avgHr = positiveRounded(w?.avg_hr);
  if (avgHr != null) tiles.push({ k: 'Avg HR', v: String(avgHr), unit: 'bpm' });
  const maxHr = positiveRounded(w?.max_hr);
  if (maxHr != null) tiles.push({ k: 'Max HR', v: String(maxHr), unit: 'bpm' });
  const watts = positiveRounded(w?.avg_power_w ?? w?.average_watts);
  if (watts != null) tiles.push({ k: 'Avg power', v: String(watts), unit: 'W' });
  const effort = workoutEffort(w);
  if (effort != null) tiles.push({ k: 'Effort', v: String(effort), unit: '/ 10' });
  const tss = positiveRounded(w?.tss);
  tiles.push({ k: 'Est. TSS', v: tss == null ? '--' : String(tss) });
  return tiles;
}

// --- Data sources ---

/**
 * What a recording actually carries, for the Data sources line ("GPS · Heart rate · Laps").
 * Empty when there is nothing beyond the summary.
 */
export function recordingFeatures(streams: StreamsLike, lapCount: number): string[] {
  const ts = streams?.time_series ?? {};
  const has = (k: string) => Array.isArray(ts[k]) && (ts[k] as unknown[]).length > 1;
  const out: string[] = [];
  if (has('latlng')) out.push('GPS');
  if (has('heartrate')) out.push('Heart rate');
  if (has('watts')) out.push('Power');
  if (has('velocity_smooth') && !has('latlng')) out.push('Speed');
  if (lapCount >= 2) out.push('Laps');
  return out;
}

/** Distance for a stat tile as number + small unit ("27860" + "m"), "—" when none was recorded. */
export function distanceTile(meters: unknown, units: MeasurementUnits, sport = ''): { v: string; unit?: string } {
  const m = Number(meters);
  if (!Number.isFinite(m) || m <= 0) return { v: '—' };
  const p = workoutDistanceParts(m, units, sport);
  return { v: p.value, unit: p.unit };
}
