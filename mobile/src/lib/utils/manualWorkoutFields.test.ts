import { describe, expect, it } from 'vitest';
import { manualTitlePlaceholder, sportHasDistance, sportHasPower } from './manualWorkoutFields';

describe('manual workout fields', () => {
  it('shows distance for sports that cover ground', () => {
    for (const s of ['run', 'bike', 'swim', 'row', 'other']) expect(sportHasDistance(s)).toBe(true);
    for (const s of ['strength', 'mobility', undefined]) expect(sportHasDistance(s)).toBe(false);
  });

  it('shows watts for run, bike, row and other', () => {
    for (const s of ['run', 'bike', 'row', 'other']) expect(sportHasPower(s)).toBe(true);
    for (const s of ['swim', 'strength', 'mobility']) expect(sportHasPower(s)).toBe(false);
  });

  it('suggests a title for the sport and time of day', () => {
    expect(manualTitlePlaceholder('strength', '06:50')).toBe('Morning strength training');
    expect(manualTitlePlaceholder('bike', '13:00')).toBe('Afternoon ride');
    expect(manualTitlePlaceholder('run', '18:30')).toBe('Evening run');
    expect(manualTitlePlaceholder('mobility', '22:00')).toBe('Night mobility session');
    expect(manualTitlePlaceholder('other', '')).toBe('Morning workout');
  });
});
