import { describe, expect, it } from 'vitest';
import { classifySession, classifyWorkout, cleanDuration, formatPlanDuration, planDurationMinutes, planTss, sessionKicker, titleHasDuration, titleWithDuration } from './sessionLabels';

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

describe('missing planned durations', () => {
  it('formatPlanDuration renders nothing for null, NaN and junk', () => {
    expect(formatPlanDuration(null)).toBeUndefined();
    expect(formatPlanDuration(undefined)).toBeUndefined();
    expect(formatPlanDuration('None')).toBeUndefined();
    expect(formatPlanDuration(Number.NaN)).toBeUndefined();
    expect(formatPlanDuration(0)).toBeUndefined();
    expect(formatPlanDuration('')).toBeUndefined();
    expect(formatPlanDuration(60)).toBe('60 min');
    expect(formatPlanDuration('45')).toBe('45 min');
  });

  it('cleanDuration drops stringified missing values', () => {
    for (const bad of ['None', 'Nonem', 'None min', 'nullm', 'null min', 'NaNm', 'undefined', '  ', null, undefined]) {
      expect(cleanDuration(bad)).toBeUndefined();
    }
    expect(cleanDuration('90m')).toBe('90m');
    expect(cleanDuration('60 min')).toBe('60 min');
  });

  it('titleWithDuration never appends "Nonem"', () => {
    expect(titleWithDuration('Gym', 'Nonem')).toBe('Gym');
    expect(titleWithDuration('Gym', 'None min')).toBe('Gym');
    expect(titleHasDuration('Gym None', 'None')).toBe(false);
  });
});

describe('planDurationMinutes (Today session cards)', () => {
  it('is undefined for a missing duration so the card shows "—", not " min"', () => {
    for (const bad of [null, undefined, '', 'None', Number.NaN, 0, -5, true]) {
      expect(planDurationMinutes(bad)).toBeUndefined();
    }
    expect(planDurationMinutes(75)).toBe(75);
    expect(planDurationMinutes('30')).toBe(30);
  });
});

describe('planTss', () => {
  it('is undefined for a missing load so cards show "—", never "null TSS"', () => {
    for (const bad of [null, undefined, '', 'None', Number.NaN, -1, true]) {
      expect(planTss(bad)).toBeUndefined();
    }
    expect(planTss(0)).toBe(0);
    expect(planTss(62.5)).toBe(62.5);
    expect(planTss('80')).toBe(80);
  });

  it('a missing load fails the Plan page "is there a TSS" check', () => {
    // The Plan rows guard with Number.isFinite(Number(w.tss)); Number(null) is 0, which passed.
    expect(Number.isFinite(Number(planTss(null)))).toBe(false);
  });
});
