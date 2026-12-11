/** Pure helpers for the wide (tablet / desktop) Today layout. */
import type { Interval, Workout, WorkoutZone } from '$lib/types/training';
import { powerBand } from '$lib/utils/powerBand';
import { readinessLabel } from '$lib/readiness';
import { compareWorkouts } from '$lib/utils/sessionOrder';
import { sessionIntervals } from '$lib/utils/sessionIntervals';

const ZONE_NUMBER: Record<WorkoutZone, number> = {
  Recovery: 1,
  Endurance: 2,
  Tempo: 3,
  Threshold: 4,
  VO2Max: 5,
  Anaerobic: 5
};

export const ZONE_RANGE_LABEL: Record<WorkoutZone, string> = {
  Recovery: 'Z1',
  Endurance: 'Z2',
  Tempo: 'Z3–Z4',
  Threshold: 'Z4',
  VO2Max: 'Z5',
  Anaerobic: 'Z6'
};

const SPORT_LABEL: Record<Workout['sport'], string> = {
  run: 'Run',
  bike: 'Bike',
  swim: 'Swim',
  row: 'Row',
  strength: 'Strength',
  mobility: 'Mobility',
  other: 'Workout'
};


export function zoneNumber(zone: WorkoutZone | undefined | null): number {
  return zone ? (ZONE_NUMBER[zone] ?? 0) : 0;
}

export function sportLabel(sport: Workout['sport'] | undefined): string {
  return sport ? (SPORT_LABEL[sport] ?? 'Workout') : 'Workout';
}

/** `pct` is the bar height as % of the chart; `zone` 0 = no target (neutral colour). */
export type ProfileBar = { grow: number; pct: number; zone: number; name: string };

/** Coggan zone for a %FTP target (same cut-offs as the Plan session sheet). */
export function zoneForFtpPct(p: number): number {
  return p < 56 ? 1 : p < 76 ? 2 : p < 91 ? 3 : p < 106 ? 4 : 5;
}

// Same geometry as the Plan session sheet's profile (96 px chart, 100% FTP line 14 px from
// the top), as percentages so the Today card draws the same shapes at any height.
const PROFILE_H = 96;
const PROFILE_TOP = 14;
const pctOfChart = (px: number) => Math.min(100, Math.round((px / PROFILE_H) * 1000) / 10);

function barFor(i: Interval): { pct: number; zone: number } {
  const ftp = typeof i.target_power_percent_ftp === 'number' && i.target_power_percent_ftp > 0 ? i.target_power_percent_ftp : null;
  const hrZone = typeof i.target_hr_zone === 'number' && i.target_hr_zone > 0 ? Math.min(5, i.target_hr_zone) : null;
  if (ftp != null) {
    return {
      pct: pctOfChart(Math.max(8, Math.round((Math.min(ftp, 130) / 100) * (PROFILE_H - PROFILE_TOP)))),
      zone: zoneForFtpPct(ftp)
    };
  }
  if (hrZone != null) return { pct: pctOfChart(14 + hrZone * 12), zone: hrZone };
  return { pct: pctOfChart(20), zone: 0 };
}

/** Most blocks a session card can draw legibly. The cards lay bars out with a fixed 4 px
 * gap, so 40 × 25 m with rests (~80 steps) spends the whole width on gaps and leaves
 * hairlines. Past this count, neighbouring blocks merge. */
export const MAX_PROFILE_BARS = 16;

/** Merges the shortest adjacent pair until at most `max` blocks remain. A merged block keeps
 * the combined duration and the harder block's height and zone, so rep + rest collapses
 * into a block at the rep's intensity and a long main set reads as one solid block. */
export function compactBars(bars: ProfileBar[], max = MAX_PROFILE_BARS): ProfileBar[] {
  const out = bars.map((b) => ({ ...b }));
  while (out.length > max) {
    let best = 0;
    for (let k = 1; k < out.length - 1; k++) {
      if (out[k].grow + out[k + 1].grow < out[best].grow + out[best + 1].grow) best = k;
    }
    const a = out[best];
    const b = out[best + 1];
    const hard = b.pct > a.pct ? b : a;
    out.splice(best, 2, {
      grow: a.grow + b.grow,
      pct: hard.pct,
      zone: Math.max(a.zone, b.zone),
      name: a.name === b.name ? a.name : ''
    });
  }
  if (out.length === bars.length) return out;
  // Merged rep + rest blocks come out identical; join runs of them into one solid block.
  return out.reduce<ProfileBar[]>((acc, b) => {
    const prev = acc.at(-1);
    if (prev && prev.zone === b.zone && prev.pct === b.pct) {
      prev.grow += b.grow;
      if (prev.name !== b.name) prev.name = '';
    } else acc.push(b);
    return acc;
  }, []);
}

/** One block per interval, drawn exactly like the Plan session sheet: width ∝ duration,
 * height ∝ %FTP (or HR zone), coloured by zone. */
export function profileBars(w: (Pick<Workout, 'structure' | 'duration_minutes' | 'primary_zone'> & { sport?: string }) | null): ProfileBar[] {
  if (!w) return [];
  const steps = sessionIntervals(w);
  if (steps.length > 0) {
    return compactBars(steps.map((i) => ({ grow: Math.max(i.duration_minutes || 0, 0.25), name: i.name || '', ...barFor(i) })));
  }
  if (w.duration_minutes > 0) {
    const zone = w.sport === 'strength' || w.sport === 'mobility' ? 0 : zoneNumber(w.primary_zone);
    return [{ grow: w.duration_minutes, name: '', pct: pctOfChart(zone > 0 ? 14 + zone * 12 : 20), zone }];
  }
  return [];
}

/** "45′", "1h", "1h 25m" (design: week strip / menus). */
export function shortDuration(minutes: number): string {
  const m = Math.max(0, Math.round(minutes || 0));
  if (m < 60) return `${m}′`;
  const h = Math.floor(m / 60);
  return `${h}h${m % 60 ? ` ${m % 60}m` : ''}`;
}

/** Session card stat: "85 min" or "4 h". */
export function statDuration(minutes: number): string {
  const m = Math.max(0, Math.round(minutes || 0));
  return m >= 60 && m % 60 === 0 ? `${m / 60} h` : `${m} min`;
}

/** Hardest interval's %FTP (0 when the session has no power targets). */
export function workPctFtp(w: Pick<Workout, 'structure'>): number {
  return (w.structure ?? []).reduce((max, i) => Math.max(max, i.target_power_percent_ftp ?? 0), 0);
}

/** "265–279" for a bike session: the hardest step's %FTP ±2.5%, the band the Plan sheet shows. */
export function workWattRange(w: Pick<Workout, 'sport' | 'structure'>, ftp: number): string | null {
  const work = workPctFtp(w);
  if (w.sport !== 'bike' || ftp <= 0 || work <= 0) return null;
  return powerBand(ftp, work).join('–');
}

/** Target for the session card: a watt range for bike sessions with FTP, else the zone. */
export function sessionTarget(w: Pick<Workout, 'sport' | 'structure' | 'primary_zone'>, ftp: number): string {
  const range = workWattRange(w, ftp);
  if (range) return `${range} W`;
  const label = ZONE_RANGE_LABEL[w.primary_zone];
  return label ? `${label} HR` : '—';
}

/** "412 TSS · 9h 5m planned" for the week strip header. */
export function weekSummary(workouts: Pick<Workout, 'projected_tss' | 'duration_minutes'>[]): string {
  const tss = workouts.reduce((a, w) => a + (Number(w.projected_tss) || 0), 0);
  const mins = Math.max(0, Math.round(workouts.reduce((a, w) => a + (Number(w.duration_minutes) || 0), 0)));
  return `${Math.round(tss)} TSS · ${Math.floor(mins / 60)}h ${mins % 60}m planned`;
}

type Movable = Pick<Workout, 'id' | 'date' | 'completed'>;

/** Same rule as /plan (planWide isMovable): not done yet, and not on a past day. */
export function canMoveSession(w: Pick<Workout, 'date' | 'completed'>, todayIso: string): boolean {
  return !w.completed && w.date >= todayIso;
}

/** The session on `targetIso` that a move of `source` there would swap with (null: plain move). */
export function swapPartner<T extends Movable>(source: Movable, targetIso: string, week: T[], todayIso: string): T | null {
  return week.find((w) => w.date === targetIso && w.id !== source.id && canMoveSession(w, todayIso)) ?? null;
}

/**
 * Date changes for moving `source` to `targetIso`: a plain move, or a swap when the
 * target day has a movable session (it takes the source's day). The same rules as dragging
 * on /plan: nothing moves when the source is done or in the past, or the target is past.
 */
export function moveChanges(source: Movable, targetIso: string, week: Movable[], todayIso: string): { id: string; date: string }[] {
  if (!targetIso || targetIso === source.date) return [];
  if (!canMoveSession(source, todayIso) || targetIso < todayIso) return [];
  const other = swapPartner(source, targetIso, week, todayIso);
  const out = [{ id: source.id, date: targetIso }];
  if (other) out.push({ id: other.id, date: source.date });
  return out;
}

/** Readiness status line: the shared label from $lib/readiness, plus a tone. */
export function readinessStatus(score: number | null): { label: string; tone: 'green' | 'amber' | 'red' | 'muted' } {
  const label = readinessLabel(score);
  if (score === null) return { label, tone: 'muted' };
  if (score >= 67) return { label, tone: 'green' };
  if (score >= 34) return { label, tone: 'amber' };
  return { label, tone: 'red' };
}

/** A day's sessions, hardest first (the first is the day's key session). */
export function daySessions<
  T extends Pick<Workout, 'date' | 'projected_tss' | 'duration_minutes'> & Partial<Pick<Workout, 'title' | 'id'>>
>(workouts: T[], iso: string): T[] {
  return workouts.filter((w) => w.date === iso).sort(compareWorkouts);
}
