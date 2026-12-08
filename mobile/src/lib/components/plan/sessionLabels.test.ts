import { describe, expect, it } from 'vitest';
import { classifySession, classifyWorkout, sessionKicker, titleHasDuration, titleWithDuration } from './sessionLabels';

describe('classifyWorkout', () => {
  it('draws strength grey as "Strength", whatever its zone says', () => {
    expect(classifyWorkout({ sport: 'strength', primary_zone: 'Recovery', title: 'Gym' })).toEqual({
      color: 'var(--text2)',
      label: 'Strength'
    });
  });
  it('uses the zone for zone work', () => {
    expect(classifyWorkout({ sport: 'row', primary_zone: 'Threshold', title: 'Team Tank AT' }).label).toBe('Key session');
    expect(classifyWorkout({ sport: 'bike', primary_zone: 'Endurance', title: 'Long ride' })).toEqual({
      color: 'var(--zone-2)',
      label: 'Endurance'
    });
  });
  it('falls back to words when there is no zone', () => {
    expect(classifySession({ sport: 'run', title: 'Sweet spot intervals' }).label).toBe('Key session');
  });
});

describe('sessionKicker', () => {
  it('reads "Key session · Row" in sentence case', () => {
    expect(sessionKicker('Key session', 'row')).toBe('Key session · Row');
    expect(sessionKicker('Also today', 'strength')).toBe('Also today · Strength');
  });
  it("doesn't repeat the sport", () => {
    expect(sessionKicker('Strength', 'strength')).toBe('Strength');
  });
});

describe('titleWithDuration', () => {
  it('adds the duration once', () => {
    expect(titleWithDuration('Cat 1 erg – 90 min', '90 min')).toBe('Cat 1 erg – 90 min');
    expect(titleWithDuration('Steady ride', '60 min')).toBe('Steady ride · 60 min');
    expect(titleWithDuration('Steady ride', undefined)).toBe('Steady ride');
    expect(titleHasDuration('Cat 1 erg – 90 min', '90 min')).toBe(true);
    expect(titleHasDuration('Cat 1 erg', '90 min')).toBe(false);
  });
});
