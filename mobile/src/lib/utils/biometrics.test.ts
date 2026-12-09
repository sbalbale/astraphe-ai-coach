import { describe, expect, it } from 'vitest';
import { currentRecoveryState, firstPositiveFiniteNumber, mergeBiometricsRefresh } from './biometrics';

describe('firstPositiveFiniteNumber', () => {
  it('returns first finite positive number', () => {
    expect(firstPositiveFiniteNumber(0, null, '63', 70)).toBe(63);
    expect(firstPositiveFiniteNumber(undefined, 49)).toBe(49);
  });

  it('returns null when no valid candidates', () => {
    expect(firstPositiveFiniteNumber(0, -1, '', null)).toBeNull();
  });
});

describe('currentRecoveryState', () => {
  const now = new Date('2026-05-30T02:00:00');

  it('prefers today row when recovery_score is finite', () => {
    const state = currentRecoveryState(
      [
        { date: '2026-05-29', recovery_score: 50 },
        { date: '2026-05-30', recovery_score: 72, readiness_score: 70 }
      ],
      0,
      now
    );
    expect(state.hasTodayRow).toBe(true);
    expect(state.row?.recovery_score).toBe(72);
    expect(state.isStale).toBe(false);
    expect(state.ageHours).toBe(0);
  });

  it('carries forward when today has only TSB-only readiness', () => {
    const state = currentRecoveryState(
      [
        { date: '2026-05-29', recovery_score: 63, readiness_score: 59 },
        { date: '2026-05-30', readiness_score: 49 }
      ],
      0,
      now
    );
    expect(state.hasTodayRow).toBe(false);
    expect(state.row?.recovery_score).toBe(63);
    expect(state.date).toBe('2026-05-29');
  });

  it('returns empty when no recovery rows exist', () => {
    const state = currentRecoveryState([{ date: '2026-05-30', readiness_score: 49 }], 0, now);
    expect(state.row).toBeNull();
    expect(state.hasTodayRow).toBe(false);
  });

  it('marks stale when carried row is older than 36h', () => {
    const oldWake = new Date('2026-05-27T06:00:00').toISOString();
    const state = currentRecoveryState(
      [{ date: '2026-05-27', recovery_score: 80, sleep_wakeup: oldWake }],
      0,
      now
    );
    expect(state.isStale).toBe(true);
    expect(state.ageHours).toBeGreaterThan(36);
  });
});

describe('currentRecoveryState age without a wake time', () => {
  it("measures age from the athlete's local midnight, counting the offset once", () => {
    // Athlete at UTC-5: local midnight of 2026-05-29 is 05:00Z; two days later is 48 h.
    const state = currentRecoveryState(
      [{ date: '2026-05-29', recovery_score: 70 }],
      -300,
      new Date('2026-05-31T05:00:00Z')
    );
    expect(state.hasTodayRow).toBe(false);
    expect(state.ageHours).toBe(48);
    expect(state.isStale).toBe(true);
  });
});

describe('currentRecoveryState with rows that have no recovery', () => {
  const now = new Date('2026-11-03T15:00:00');

  it('ignores a weight-only row for today (no 0% recovery)', () => {
    const state = currentRecoveryState(
      [{ date: '2026-11-03', recovery_score: null, weight_kg: 68 } as any],
      0,
      now
    );
    expect(state.row).toBeNull();
    expect(state.hasTodayRow).toBe(false);
  });

  it('carries forward the last real recovery past a weight-only today', () => {
    const state = currentRecoveryState(
      [
        { date: '2026-11-02', recovery_score: 71 } as any,
        { date: '2026-11-03', recovery_score: null, weight_kg: 68 } as any,
      ],
      0,
      now
    );
    expect(state.row?.recovery_score).toBe(71);
    expect(state.hasTodayRow).toBe(false);
  });

  it('still treats a real 0 as a score', () => {
    const state = currentRecoveryState([{ date: '2026-11-03', recovery_score: 0 } as any], 0, now);
    expect(state.hasTodayRow).toBe(true);
  });
});

describe('mergeBiometricsRefresh', () => {
  const page = (start: string, hasMore: boolean, nextBefore: string | null) => ({
    limit: 60,
    start_date: start,
    end_date: null,
    has_more: hasMore,
    next_before: nextBefore
  });

  it('keeps older pages already loaded and their cursor', () => {
    const existing = {
      series: [
        { date: '2026-08-01', hrv_rmssd: 50, sleep_duration_min: 420, sleep_score: 70 },
        { date: '2026-10-01', hrv_rmssd: 55, sleep_duration_min: 480, sleep_score: 80 }
      ],
      hrvData: [50, 55],
      sleepData: [7, 8],
      sleepScores: [70, 80],
      page: page('2026-08-01', true, '2026-08-01')
    };
    const fresh = {
      series: [{ date: '2026-10-01', hrv_rmssd: 60, sleep_duration_min: 450, sleep_score: 85 }],
      hrvData: [60],
      sleepData: [7.5],
      sleepScores: [85],
      page: page('2026-10-01', true, '2026-10-01')
    };
    const merged = mergeBiometricsRefresh(existing, fresh);
    expect(merged.series?.map((r) => r.date)).toEqual(['2026-08-01', '2026-10-01']);
    expect(merged.series?.[1].hrv_rmssd).toBe(60);
    expect(merged.hrvData).toEqual([50, 60]);
    expect(merged.sleepData).toEqual([7, 7.5]);
    expect(merged.sleepScores).toEqual([70, 85]);
    expect(merged.page).toMatchObject({ start_date: '2026-08-01', has_more: true, next_before: '2026-08-01' });
  });

  it('is the fresh page when nothing older was loaded', () => {
    const fresh = { series: [{ date: '2026-10-01' }], page: page('2026-08-03', false, null) };
    expect(mergeBiometricsRefresh({ series: [{ date: '2026-10-01' }] }, fresh)).toBe(fresh);
    expect(mergeBiometricsRefresh(null, fresh)).toBe(fresh);
  });
});

describe('recoveryDayLabel and waitingForSleep', () => {
  it('names today, yesterday and older days', async () => {
    const { recoveryDayLabel } = await import('./biometrics');
    expect(recoveryDayLabel('2026-12-09', '2026-12-09')).toBe('Today');
    expect(recoveryDayLabel('2026-12-08', '2026-12-09')).toBe('Yesterday');
    expect(recoveryDayLabel('2026-12-07', '2026-12-09')).toBe('Mon 7 Dec');
    expect(recoveryDayLabel(null, '2026-12-09')).toBe('Yesterday');
  });

  it('steps back across a month boundary', async () => {
    const { previousIsoDay } = await import('./biometrics');
    expect(previousIsoDay('2026-12-01')).toBe('2026-11-30');
    expect(previousIsoDay('2026-03-01')).toBe('2026-02-28');
  });

  it('waits for sleep only when the current row is an earlier day', async () => {
    const { waitingForSleep } = await import('./biometrics');
    const now = new Date('2026-12-09T09:00:00');
    expect(waitingForSleep(currentRecoveryState([{ date: '2026-12-07', recovery_score: 82 }], 0, now))).toBe(true);
    expect(waitingForSleep(currentRecoveryState([{ date: '2026-12-09', recovery_score: 82 }], 0, now))).toBe(false);
    expect(waitingForSleep(currentRecoveryState([], 0, now))).toBe(false);
  });
});
