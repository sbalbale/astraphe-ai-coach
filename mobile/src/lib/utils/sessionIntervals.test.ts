import { describe, expect, it } from 'vitest';
import { plannedRpe, sessionIntervals } from './sessionIntervals';
import { profileBars } from '$lib/components/wide/today/todayWide';
import { toWideSession } from '$lib/components/wide/plan/planWide';
import type { Workout } from '$lib/types/training';

const gymBlock = { name: 'Strength', duration_minutes: 60, target_hr_zone: 1, description: '' };

describe('sessionIntervals', () => {
  it('drops the Z1 target the planner writes on gym and mobility blocks', () => {
    expect(sessionIntervals({ sport: 'strength', structure: [gymBlock] })).toEqual([
      { name: 'Strength', duration_minutes: 60, description: '' }
    ]);
    expect(sessionIntervals({ sport: 'mobility', structure: [gymBlock] })[0].target_hr_zone).toBeUndefined();
  });

  it('keeps endurance targets', () => {
    expect(sessionIntervals({ sport: 'run', structure: [gymBlock] })[0].target_hr_zone).toBe(1);
  });

  it('gives the planned effort for gym sessions only', () => {
    expect(plannedRpe('strength')).toBe(6);
    expect(plannedRpe('mobility')).toBe(3);
    expect(plannedRpe('run')).toBeNull();
  });

  it('draws a planned lift without a zone on Today and the wide plan', () => {
    expect(profileBars({ sport: 'strength', duration_minutes: 60, primary_zone: 'Recovery', structure: [gymBlock] })[0].zone).toBe(0);
    expect(profileBars({ sport: 'strength', duration_minutes: 60, primary_zone: 'Recovery', structure: [] })[0].zone).toBe(0);
    const w = { id: 'p1', date: '2026-12-10', sport: 'strength', title: 'Lift', duration_minutes: 60, primary_zone: 'Recovery', structure: [gymBlock] } as unknown as Workout;
    const s = toWideSession(w);
    expect(s.steps[0].zone).toBe(0);
    expect(s.steps[0].target).toBeUndefined();
  });
});
