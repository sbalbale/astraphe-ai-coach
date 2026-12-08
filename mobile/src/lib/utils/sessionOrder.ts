/**
 * One order for a day's planned sessions, everywhere (Today, Plan week / month / calendar,
 * the store): hardest first, so the first is the day's key session. Ties go by duration,
 * then title, then id, so the order never depends on how the rows arrived.
 */
import type { Workout } from '$lib/types/training';

export type SessionRank = {
  tss?: number | string | null;
  minutes?: number | null;
  title?: string | null;
  id?: string | null;
};

export function compareHardestFirst(a: SessionRank, b: SessionRank): number {
  const tss = (Number(b.tss) || 0) - (Number(a.tss) || 0);
  if (tss) return tss;
  const mins = (Number(b.minutes) || 0) - (Number(a.minutes) || 0);
  if (mins) return mins;
  const ta = a.title ?? '';
  const tb = b.title ?? '';
  if (ta !== tb) return ta < tb ? -1 : 1;
  const ia = a.id ?? '';
  const ib = b.id ?? '';
  return ia === ib ? 0 : ia < ib ? -1 : 1;
}

type RankedWorkout = Pick<Workout, 'date' | 'projected_tss' | 'duration_minutes'> &
  Partial<Pick<Workout, 'title' | 'id'>>;

export function workoutRank(w: RankedWorkout): SessionRank {
  return { tss: w.projected_tss, minutes: w.duration_minutes, title: w.title, id: w.id };
}

/** By date (ISO strings sort chronologically), then hardest first within a day. */
export function compareWorkouts(a: RankedWorkout, b: RankedWorkout): number {
  if (a.date !== b.date) return a.date < b.date ? -1 : 1;
  return compareHardestFirst(workoutRank(a), workoutRank(b));
}
