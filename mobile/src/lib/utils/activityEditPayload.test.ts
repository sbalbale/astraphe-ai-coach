import { describe, expect, it } from 'vitest';
import { buildEditPayload } from './activityEditPayload';

const original = { started_at: '2026-12-07T17:22:34.000Z', duration_seconds: 3394 };
const formStart = new Date('2026-12-07T17:22:00.000Z');
const noTiming = { startedAt: formStart, durationSecs: 3420, dateChanged: false, timeChanged: false, durationChanged: false };

describe('buildEditPayload', () => {
  it('sends only the title when only the title changed', () => {
    const p = buildEditPayload(original, noTiming, [
      { key: 'title', value: 'New', changed: true },
      { key: 'avg_hr', value: 146, changed: false }
    ]);
    expect(p).toEqual({ title: 'New' });
  });

  it('sends nothing when nothing changed', () => {
    expect(buildEditPayload(original, noTiming, [{ key: 'title', value: 'x', changed: false }])).toEqual({});
  });

  it('keeps the exact start when only the duration changed', () => {
    const p = buildEditPayload(original, { ...noTiming, durationSecs: 3600, durationChanged: true }, []);
    expect(p).toEqual({
      started_at: '2026-12-07T17:22:34.000Z',
      ended_at: '2026-12-07T18:22:34.000Z',
      duration_seconds: 3600
    });
  });

  it('keeps the exact duration and the seconds when only the date changed', () => {
    const p = buildEditPayload(original, { ...noTiming, startedAt: new Date('2026-12-06T17:22:00.000Z'), dateChanged: true }, []);
    expect(p.started_at).toBe('2026-12-06T17:22:34.000Z');
    expect(p.duration_seconds).toBe(3394);
    expect(p.ended_at).toBe(new Date(Date.parse('2026-12-06T17:22:34.000Z') + 3394_000).toISOString());
  });

  it('uses the form time when the start time changed', () => {
    const p = buildEditPayload(original, { ...noTiming, startedAt: new Date('2026-12-07T16:00:00.000Z'), timeChanged: true }, []);
    expect(p.started_at).toBe('2026-12-07T16:00:00.000Z');
    expect(p.duration_seconds).toBe(3394);
  });

  it('sends null for a cleared field', () => {
    expect(buildEditPayload(original, noTiming, [{ key: 'max_hr', value: null, changed: true }])).toEqual({ max_hr: null });
  });

  it('sends a changed RPE alone, and null when it was cleared', () => {
    expect(buildEditPayload(original, noTiming, [
      { key: 'title', value: 'Lift', changed: false },
      { key: 'rpe', value: 8, changed: true }
    ])).toEqual({ rpe: 8 });
    expect(buildEditPayload(original, noTiming, [{ key: 'rpe', value: null, changed: true }])).toEqual({ rpe: null });
    expect(buildEditPayload(original, noTiming, [{ key: 'rpe', value: 6, changed: false }])).toEqual({});
  });
});
