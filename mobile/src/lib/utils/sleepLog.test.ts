import { describe, expect, it } from 'vitest';
import { localDayOf, sleepTimes } from './sleepLog';

const hm = (d: Date) => `${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}`;

describe('sleepTimes', () => {
  it('evening bedtime stays on "Night of" and wakes the next morning', () => {
    const t = sleepTimes('2026-12-06', '22:00', '06:30')!;
    expect(localDayOf(t.bedtimeDt)).toBe('2026-12-06');
    expect(hm(t.bedtimeDt)).toBe('22:00');
    expect(localDayOf(t.wakeupDt)).toBe('2026-12-07');
    expect(t.durationMin).toBe(510);
  });

  it('a bedtime after midnight falls on the day after "Night of"', () => {
    const t = sleepTimes('2026-12-06', '00:30', '06:30')!;
    expect(localDayOf(t.bedtimeDt)).toBe('2026-12-07');
    expect(hm(t.bedtimeDt)).toBe('00:30');
    expect(localDayOf(t.wakeupDt)).toBe('2026-12-07');
    expect(t.durationMin).toBe(360);
  });

  it('late-morning bedtime (before noon) also counts as after midnight', () => {
    const t = sleepTimes('2026-12-06', '04:00', '11:00')!;
    expect(localDayOf(t.bedtimeDt)).toBe('2026-12-07');
    expect(t.durationMin).toBe(420);
  });

  it('noon or later is the evening of "Night of"', () => {
    const t = sleepTimes('2026-12-06', '12:00', '13:00')!;
    expect(localDayOf(t.bedtimeDt)).toBe('2026-12-06');
    expect(t.durationMin).toBe(60);
  });

  it('crosses a month end', () => {
    const t = sleepTimes('2026-11-30', '01:00', '07:00')!;
    expect(localDayOf(t.bedtimeDt)).toBe('2026-12-01');
    expect(localDayOf(t.wakeupDt)).toBe('2026-12-01');
  });

  it('after-midnight bedtime with a wake time earlier on the clock wakes the next day', () => {
    const t = sleepTimes('2026-12-06', '02:00', '01:00')!;
    expect(localDayOf(t.wakeupDt)).toBe('2026-12-08');
    expect(t.durationMin).toBe(23 * 60);
  });

  it('rejects malformed input', () => {
    expect(sleepTimes('', '22:00', '06:00')).toBeNull();
    expect(sleepTimes('2026-12-06', 'xx', '06:00')).toBeNull();
  });
});
