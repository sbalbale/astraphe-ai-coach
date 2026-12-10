import { describe, expect, it } from 'vitest';
import { formatRpe, normalizeRpe, rpeLabel, rpeSourceNote, rpeSummary } from './rpe';

describe('rpe', () => {
  it('labels each step on the CR10 scale', () => {
    expect(rpeLabel(1)).toBe('Very easy');
    expect(rpeLabel(7)).toBe('Very hard');
    expect(rpeLabel(10)).toBe('Max');
    expect(rpeLabel(6.5)).toBe('Very hard');
    expect(rpeLabel(0)).toBe('');
    expect(rpeLabel(null)).toBe('');
  });

  it('formats whole and half values', () => {
    expect(formatRpe(7)).toBe('7');
    expect(formatRpe(6.5)).toBe('6.5');
  });

  it('summarises the stored rpe', () => {
    expect(rpeSummary({ rpe: 7 })).toBe('RPE 7 · Very hard');
    expect(rpeSummary({ rpe: null })).toBeNull();
    expect(rpeSummary({})).toBeNull();
  });

  it('notes vendor and coach values only', () => {
    expect(rpeSourceNote({ rpe: 6, rpe_source: 'vendor', primary_source: 'strava' })).toBe('from Strava');
    expect(rpeSourceNote({ rpe: 6, rpe_source: 'vendor', garmin_activity_id: 1 })).toBe('from Garmin');
    expect(rpeSourceNote({ rpe: 6, rpe_source: 'coach' })).toBe('from your coach');
    expect(rpeSourceNote({ rpe: 6, rpe_source: 'user' })).toBeNull();
    expect(rpeSourceNote({ rpe: 6 })).toBeNull();
  });

  it('normalises what is sent', () => {
    expect(normalizeRpe(7)).toBe(7);
    expect(normalizeRpe('6.55')).toBe(6.6);
    expect(normalizeRpe(null)).toBeNull();
    expect(normalizeRpe(0)).toBeNull();
    expect(normalizeRpe(11)).toBeNull();
  });
});
