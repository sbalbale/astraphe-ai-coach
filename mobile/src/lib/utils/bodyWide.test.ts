import { describe, expect, it } from 'vitest';
import {
  baselineBefore,
  bodyEyebrow,
  dayStrain,
  hourTicks,
  nightWindowLabel,
  recoveryWhy,
  sourcesLabel,
  workoutMeta,
  workoutStrainSplit,
  workoutsOn
} from './bodyWide';
import { groupByLocalDay } from './localDay';

describe('nightWindowLabel / sourcesLabel / bodyEyebrow', () => {
  it('labels the night ending on the wake day', () => {
    expect(nightWindowLabel('2026-11-02')).toBe('Sun → Mon 2 Nov');
  });

  it('lists devices once, skipping Astraphe-computed scores', () => {
    const row = { metric_sources: { hrv_rmssd: 'whoop', sleep_duration_min: 'garmin', recovery_score: 'astraphe', resting_hr: 'whoop' }, hrv_source: 'whoop' };
    expect(sourcesLabel(row)).toBe('WHOOP + Garmin');
    expect(sourcesLabel(null)).toBe('');
  });

  it('joins window and sources, dropping empty parts', () => {
    expect(bodyEyebrow('2026-11-02', { hrv_source: 'garmin' })).toBe('Sun → Mon 2 Nov · Garmin');
    expect(bodyEyebrow('2026-11-02', {})).toBe('Sun → Mon 2 Nov');
  });
});


const series = [
  { date: '2026-10-27', hrv_rmssd: 50, resting_hr: 50 },
  { date: '2026-10-28', hrv_rmssd: 50, resting_hr: 50 },
  { date: '2026-10-29', hrv_rmssd: 50, resting_hr: 52 },
  { date: '2026-11-02', hrv_rmssd: 55, resting_hr: 48, sleep_duration_min: 462 }
];

describe('baselines', () => {
  it('averages the days before, excluding the day itself', () => {
    expect(baselineBefore(series, '2026-11-02', 'hrv_rmssd')).toBe(50);
    expect(baselineBefore(series, '2026-10-27', 'hrv_rmssd')).toBeNull();
  });

  it('explains a day from its own numbers', () => {
    expect(recoveryWhy(series, '2026-11-02')).toBe('HRV 10% above your 7-day baseline, resting HR 3 bpm lower, 7h 42m asleep.');
    expect(recoveryWhy(series, '2026-11-01')).toBeNull();
  });
});

describe('dayStrain', () => {
  // score = 100 * (1 - e^(-load / 150)); loads add, scores don't.
  const score = (load: number) => Math.round(100 * (1 - Math.exp(-load / 150)));
  const load = (s: number) => -150 * Math.log(1 - s / 100);

  it('combines workouts on the saturating scale when they exceed the stored score', () => {
    // stored day strain not refreshed yet (20): workouts 40 and 75 TSS (= 50) combine to 70, not 90
    const r = dayStrain({ strain_score: 20 }, [{ strain_score: 40 }, { tss: 75 }]);
    expect(r.score).toBe(score(load(40) + load(50)));
    expect(r.score).toBe(70);
    expect(r.activity).toBe(0);
    expect(r.workouts.reduce((a, p) => a + p.value, 0)).toBe(r.score);
  });

  it('shows all-day activity even when the workouts alone would over-add', () => {
    // the bug: 16 + 33 = 49 hid the all-day part of a stored 51
    const r = dayStrain({ strain_score: 51 }, [{ strain_score: 16 }, { strain_score: 33 }]);
    expect(r.score).toBe(51);
    expect(r.activity).toBeGreaterThan(0);
    expect(r.workouts.reduce((a, p) => a + p.value, 0) + r.activity).toBe(51);
  });

  it('attributes stored strain beyond workouts to daily activity', () => {
    const r = dayStrain({ strain_score: 64 }, [{ strain_score: 58 }]);
    expect(r.score).toBe(64);
    expect(r.activity).toBeGreaterThan(0);
    expect(r.workouts[0].value + r.activity).toBe(64);
  });

  it('treats rounding noise as no activity', () => {
    // 16 and 33 combine to 44: a stored 44 is workouts only (a stored 47 has ~4 of activity)
    const r = dayStrain({ strain_score: 44 }, [{ strain_score: 16 }, { strain_score: 33 }]);
    expect(r.activity).toBe(0);
    expect(r.workouts.reduce((a, p) => a + p.value, 0)).toBe(r.score);
  });

  it('a rest day is all activity, and nothing at all is 0', () => {
    expect(dayStrain({ strain_score: 12.4 }, [])).toEqual({ score: 12, workouts: [], activity: 12, cardio: 12, muscular: 0, hasLoads: false });
    expect(dayStrain(null, []).score).toBe(0);
  });

  it('counts everything as heart rate when the loads are missing', () => {
    const r = dayStrain({ strain_score: 51 }, [{ strain_score: 16 }, { strain_score: 33 }]);
    expect(r.muscular).toBe(0);
    expect(r.cardio).toBe(51);
    expect(r.workouts.every((p) => p.muscular === 0 && p.cardio === p.value)).toBe(true);
    expect(r.hasLoads).toBe(false);
  });

  it('splits heart rate and muscular in proportion to the stored loads', () => {
    // a lift: 30 cardio + 20 muscular load = 50 -> 28; plus all-day heart rate
    const lift = { strain_score: score(50), strain_load_cv: 30, strain_load_nm: 20 };
    const bio = { strain_score: score(80), strain_load_cv: 60, strain_load_nm: 20 };
    const r = dayStrain(bio, [lift]);
    expect(r.score).toBe(score(80));
    expect(r.cardio + r.muscular).toBe(r.score);
    expect(r.muscular).toBe(Math.round((r.score * 20) / 80));
    expect(r.hasLoads).toBe(true);
    // all-day activity is heart rate
    expect(r.activity).toBeGreaterThan(0);
    const p = r.workouts[0];
    expect(p.cardio + p.muscular).toBe(p.value);
    expect(p.muscular).toBe(Math.round((p.value * 20) / 50));
  });

  it('uses the workouts’ muscular load while the day row is stale', () => {
    const row = { strain_score: score(60), strain_load_cv: 30, strain_load_nm: 30 };
    const r = dayStrain({ strain_score: 10 }, [row]);
    expect(r.score).toBe(score(60));
    expect(r.muscular).toBe(Math.round(r.score / 2));
    expect(r.cardio + r.muscular).toBe(r.score);
  });

  it('works from loads alone when the score is missing', () => {
    const r = dayStrain(null, [{ strain_load_cv: 0, strain_load_nm: 36 }]);
    expect(r.score).toBe(score(36));
    expect(r.muscular).toBe(r.score);
    expect(r.cardio).toBe(0);
  });
});

describe('workoutStrainSplit', () => {
  it('splits a workout by its loads and adds up to its strain', () => {
    const s = workoutStrainSplit({ strain_score: 33, strain_load_cv: 45, strain_load_nm: 15 });
    expect(s).toEqual({ score: 33, cardio: 25, muscular: 8 });
  });

  it('is all heart rate without loads, and falls back to TSS', () => {
    expect(workoutStrainSplit({ strain_score: 20.4 })).toEqual({ score: 20, cardio: 20, muscular: 0 });
    expect(workoutStrainSplit({ tss: 75 })).toEqual({ score: 50, cardio: 50, muscular: 0 });
    expect(workoutStrainSplit({})).toEqual({ score: 0, cardio: 0, muscular: 0 });
  });
});

describe('workoutMeta / hourTicks', () => {
  it('formats duration, HR and TSS when present', () => {
    expect(workoutMeta({ duration_seconds: 5100, avg_hr: 148, tss: 92 })).toBe('1h 25m · 148 bpm avg · 92 TSS');
    expect(workoutMeta({ duration_seconds: 2520 })).toBe('42m');
  });

  it('places round even hours across the night', () => {
    const start = new Date(2026, 10, 1, 22, 51).getTime();
    const end = new Date(2026, 10, 2, 7, 12).getTime();
    const ticks = hourTicks(start, end);
    expect(ticks.map((t) => t.label)).toEqual(['00:00', '02:00', '04:00', '06:00']);
    expect(ticks[0].pct).toBeGreaterThan(0);
    expect(ticks[ticks.length - 1].pct).toBeLessThan(100);
  });
});


describe('ownStrainNote', () => {
  it("names the workout's own strain when its share of the day is smaller", async () => {
    const { dayStrain, ownStrainNote } = await import('./bodyWide');
    const a = { id: 'a', strain_score: 50 };
    const b = { id: 'b', strain_score: 20 };
    const day = dayStrain({ strain_score: 60 }, [a, b]);
    const pa = day.workouts[0];
    expect(pa.value).toBeLessThan(50);
    expect(ownStrainNote(pa)).toBe('50 on its own');
  });

  it('says nothing when the workout is the whole day', async () => {
    const { dayStrain, ownStrainNote } = await import('./bodyWide');
    const day = dayStrain({ strain_score: 50 }, [{ id: 'a', strain_score: 50 }]);
    expect(ownStrainNote(day.workouts[0])).toBeNull();
  });
});

describe('workoutsOn', () => {
  const ws = [
    { id: 'a', started_at: '2026-11-03T15:00:00Z' },
    { id: 'b', started_at: '2026-11-01T12:00:00Z' }
  ];
  it('gives the same answer with or without the memoized day map', () => {
    const byDay = groupByLocalDay(ws);
    for (const day of ['2026-11-01', '2026-11-02', '2026-11-03']) {
      expect(workoutsOn(ws, day, byDay)).toEqual(workoutsOn(ws, day));
    }
    expect(workoutsOn(undefined, '2026-11-01')).toEqual([]);
  });
});
