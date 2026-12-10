import type { Workout } from '$lib/types/training';

/** Gym and mobility sessions have no heart-rate or power target: the planner still writes a
 * Z1 block for them, which would read as "Z1 · Recovery". Their steps without targets. */
export function sessionIntervals(w: { sport?: string; structure?: Workout['structure'] | null }): Workout['structure'] {
  const steps = (w.structure ?? []).filter(Boolean);
  if (w.sport !== 'strength' && w.sport !== 'mobility') return steps;
  return steps.map((i) => {
    const { target_hr_zone: _hr, target_power_percent_ftp: _pct, ...rest } = i;
    return rest;
  });
}

/** The effort a gym or mobility session is planned at (the strain model's default RPE). */
export function plannedRpe(sport: string | null | undefined): number | null {
  return sport === 'strength' ? 6 : sport === 'mobility' ? 3 : null;
}
