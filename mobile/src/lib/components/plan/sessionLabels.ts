/**
 * How a planned session is named and coloured, shared by the phone Plan (week, month, sheet)
 * and phone Today, so one session reads the same on both.
 */
import type { Workout } from '$lib/types/training';
import { sportLabel, zoneNumber } from '$lib/components/wide/today/todayWide';

export type Classifiable = {
  /** Sport (run, bike, row, strength…). */
  sport?: string;
  /** 1–5 from primary_zone (0: strength / mobility or unknown). */
  zone?: number;
  /** primary_zone name, used as a word fallback when there's no zone. */
  intensity?: string;
  title?: string;
};

/** Session category → colour/label, matching the plan legend (VO2, threshold, endurance, recovery, strength). */
export function classifySession(w: Classifiable): { color: string; label: string } {
  // The session's zone (primary_zone) decides, as on the wide calendar; words are the fallback.
  const t0 = (w.sport ?? '').toLowerCase();
  if (t0 === 'strength' || t0 === 'mobility') return { color: 'var(--text2)', label: 'Strength' };
  const z = w.zone ?? 0;
  if (z >= 4) return { color: `var(--zone-${z})`, label: 'Key session' };
  if (z === 3) return { color: 'var(--zone-3)', label: 'Tempo' };
  if (z === 2) return { color: 'var(--zone-2)', label: 'Endurance' };
  if (z === 1) return { color: 'var(--zone-1)', label: 'Recovery' };
  const key = `${w.intensity ?? ''} ${w.sport ?? ''} ${w.title ?? ''}`.toLowerCase();
  if (/\b(rest|off)\b/.test(key)) return { color: 'transparent', label: 'Rest' };
  if (/vo2|anaerobic|sprint|max/.test(key)) return { color: 'var(--zone-5)', label: 'Key session' };
  if (/threshold|sweet ?spot|tempo|interval|ftp|race/.test(key)) return { color: 'var(--zone-4)', label: 'Key session' };
  if (/strength|gym|lift|mobility|yoga|stretch/.test(key)) return { color: 'var(--text2)', label: 'Strength' };
  if (/long|endurance|aerobic|z2/.test(key)) return { color: 'var(--zone-2)', label: 'Endurance' };
  if (/recovery|easy|spin|z1|flush/.test(key)) return { color: 'var(--zone-1)', label: 'Recovery' };
  if (t0.includes('run')) return { color: 'var(--zone-1)', label: 'Run' };
  if (t0.includes('bike') || t0.includes('ride')) return { color: 'var(--zone-2)', label: 'Ride' };
  return { color: 'var(--blue)', label: w.sport ? sportLabel(w.sport as Workout['sport']) : 'Session' };
}

/** A training_plans row as `classifySession` reads it. */
export function classifyWorkout(w: Pick<Workout, 'sport' | 'primary_zone' | 'title'>): { color: string; label: string } {
  const noZone = w.sport === 'strength' || w.sport === 'mobility';
  return classifySession({
    sport: w.sport,
    zone: noZone ? 0 : zoneNumber(w.primary_zone),
    intensity: w.primary_zone,
    title: w.title
  });
}

/** "Key session · Row"; no repeat when the lead already names the sport ("Strength"). */
export function sessionKicker(lead: string, sport?: string): string {
  const s = sport ? sportLabel(sport as Workout['sport']) : '';
  return s && s.toLowerCase() !== lead.toLowerCase() ? `${lead} · ${s}` : lead;
}

/** The title already says how long it is ("Cat 1 erg – 90 min"): don't add the duration again. */
export function titleHasDuration(title: string | undefined | null, duration: string | undefined | null): boolean {
  const d = cleanDuration(duration);
  return !!d && String(title ?? '').includes(d);
}

/** "Cat 1 erg · 90 min", or just the title when it already carries the duration. */
export function titleWithDuration(title: string, duration: string | undefined | null): string {
  const d = cleanDuration(duration);
  return d && !titleHasDuration(title, d) ? `${title} · ${d}` : title;
}

/** A planned session's minutes as a positive number, or undefined when missing (null, NaN, "None", 0). */
export function planDurationMinutes(minutes: unknown): number | undefined {
  if (minutes == null || minutes === '' || typeof minutes === 'boolean') return undefined;
  const n = Number(minutes);
  return Number.isFinite(n) && n > 0 ? n : undefined;
}

/** A planned session's projected TSS, or undefined when missing (null, NaN, "None", negative). 0 is kept. */
export function planTss(tss: unknown): number | undefined {
  if (tss == null || tss === '' || typeof tss === 'boolean') return undefined;
  const n = Number(tss);
  return Number.isFinite(n) && n >= 0 ? n : undefined;
}

/** "90 min" for a planned session's minutes, or undefined when there's no usable duration. */
export function formatPlanDuration(minutes: unknown): string | undefined {
  const n = planDurationMinutes(minutes);
  return n === undefined ? undefined : `${n} min`;
}

/**
 * A duration label, or undefined when it's empty or a stringified missing value
 * ("None", "Nonem", "null min", "NaNm"…) that a server or formatter let through.
 */
export function cleanDuration(duration: string | undefined | null): string | undefined {
  const d = String(duration ?? '').trim();
  if (!d || /^(none|null|undefined|nan)\s*(m|min|mins|minutes|′)?$/i.test(d)) return undefined;
  return d;
}
