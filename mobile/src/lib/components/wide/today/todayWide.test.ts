import { describe, expect, it } from 'vitest';
import {
  canMoveSession,
  daySessions,
  moveChanges,
  swapPartner,
  profileBars,
  readinessStatus,
  sessionTarget,
  shortDuration,
  statDuration,
  weekSummary
} from './todayWide';

describe('profileBars', () => {
  it('draws blocks like the Plan sheet: width by duration, height by %FTP, colour by zone', () => {
    const bars = profileBars({
      duration_minutes: 50,
      primary_zone: 'Threshold',
      structure: [
        { name: 'Warm-up', duration_minutes: 10, target_power_percent_ftp: 60 },
        { name: 'Block', duration_minutes: 12, target_power_percent_ftp: 95 },
        { name: 'Easy', duration_minutes: 5, target_hr_zone: 1 },
        { name: 'Tempo', duration_minutes: 13, target_power_percent_ftp: 80 },
        { name: 'Cool down', duration_minutes: 10 }
      ]
    });
    expect(bars.map((b) => b.zone)).toEqual([2, 4, 1, 3, 0]);
    // 95% FTP → 78 px of the 96 px chart, as on the Plan sheet.
    expect(bars[1]).toMatchObject({ grow: 12, pct: 81.3 });
    expect(bars[0].pct).toBeLessThan(bars[3].pct);
  });

  it('merges many short reps into a few readable blocks (40 × 25 m swim)', () => {
    const reps = Array.from({ length: 40 }, () => [
      { name: '25m', duration_minutes: 0.4, target_hr_zone: 3 },
      { name: 'Rest', duration_minutes: 0.25, target_hr_zone: 1 }
    ]).flat();
    const bars = profileBars({
      duration_minutes: 60,
      primary_zone: 'Endurance',
      structure: [
        { name: 'Warm-up', duration_minutes: 15, target_hr_zone: 2 },
        ...reps,
        { name: 'Cool down', duration_minutes: 10, target_hr_zone: 1 }
      ]
    });
    expect(bars.length).toBeLessThanOrEqual(16);
    // Warm-up and cool-down stay their own blocks; the main set reads at the rep zone.
    expect(bars[0]).toMatchObject({ name: 'Warm-up', grow: 15 });
    expect(bars.at(-1)).toMatchObject({ name: 'Cool down', grow: 10 });
    expect(bars.slice(1, -1).every((b) => b.zone === 3)).toBe(true);
    const total = bars.reduce((s, b) => s + b.grow, 0);
    expect(total).toBeCloseTo(15 + 40 * 0.65 + 10);
  });

  it('falls back to one bar at the session zone, and none for no session', () => {
    expect(profileBars({ duration_minutes: 90, primary_zone: 'Endurance', structure: [] })).toHaveLength(1);
    expect(profileBars(null)).toEqual([]);
  });
});

describe('formatting', () => {
  it('formats durations', () => {
    expect(shortDuration(45)).toBe('45′');
    expect(shortDuration(60)).toBe('1h');
    expect(shortDuration(85)).toBe('1h 25m');
    expect(statDuration(85)).toBe('85 min');
    expect(statDuration(240)).toBe('4 h');
  });

  it('shows a watt range for bike sessions with FTP, else the zone', () => {
    const w = { sport: 'bike' as const, primary_zone: 'Threshold' as const, structure: [{ name: 'b', duration_minutes: 12, target_power_percent_ftp: 90 }] };
    expect(sessionTarget(w, 262)).toBe('225–250 W'); // 90% ±5% FTP, as on the Plan sheet and planned vs actual
    expect(sessionTarget(w, 0)).toBe('Z4 HR');
    expect(sessionTarget({ ...w, sport: 'run' }, 262)).toBe('Z4 HR');
  });

  it('sums the week', () => {
    expect(weekSummary([{ projected_tss: 92, duration_minutes: 85 }, { projected_tss: 64, duration_minutes: 90 }])).toBe(
      '156 TSS · 2h 55m planned'
    );
    // Fractional minutes round as a whole, never "0h 60m".
    expect(weekSummary([{ projected_tss: 10, duration_minutes: 59.6 }])).toBe('10 TSS · 1h 0m planned');
  });

  it('labels readiness', () => {
    expect(readinessStatus(null).tone).toBe('muted');
    expect(readinessStatus(80).label).toBe('Good to train');
    expect(readinessStatus(65).label).toBe('Train as planned');
    expect(readinessStatus(20).tone).toBe('red');
  });
});

describe('moveChanges', () => {
  const today = '2026-11-02';
  const week = [
    { id: 'a', date: '2026-11-02', completed: false },
    { id: 'b', date: '2026-11-04', completed: false },
    { id: 'c', date: '2026-11-05', completed: true },
    { id: 'missed', date: '2026-11-01', completed: false }
  ];

  it('moves to a free day', () => {
    expect(moveChanges(week[0], '2026-11-03', week, today)).toEqual([{ id: 'a', date: '2026-11-03' }]);
  });

  it('swaps with the target day session', () => {
    expect(moveChanges(week[0], '2026-11-04', week, today)).toEqual([
      { id: 'a', date: '2026-11-04' },
      { id: 'b', date: '2026-11-02' }
    ]);
    expect(swapPartner(week[0], '2026-11-04', week, today)?.id).toBe('b');
  });

  it('does not move a completed session out of its day', () => {
    expect(moveChanges(week[0], '2026-11-05', week, today)).toEqual([{ id: 'a', date: '2026-11-05' }]);
    expect(moveChanges(week[2], '2026-11-06', week, today)).toEqual([]);
  });

  it('is a no-op for the same day', () => {
    expect(moveChanges(week[0], '2026-11-02', week, today)).toEqual([]);
  });

  it('never moves into the past or swaps an upcoming session back into it', () => {
    expect(moveChanges(week[0], '2026-11-01', week, today)).toEqual([]);
    // A missed session from yesterday can't be moved, so 'b' never lands in the past.
    expect(moveChanges(week[3], '2026-11-04', week, today)).toEqual([]);
    expect(canMoveSession(week[3], today)).toBe(false);
    expect(canMoveSession(week[0], today)).toBe(true);
  });
});

describe('daySessions', () => {
  it("lists every session on the day, hardest first", () => {
    const ws = [
      { id: 'st', date: '2026-11-03', projected_tss: 30, duration_minutes: 60 },
      { id: 'tank', date: '2026-11-03', projected_tss: 94, duration_minutes: 60 },
      { id: 'other-day', date: '2026-11-04', projected_tss: 200, duration_minutes: 90 }
    ];
    expect(daySessions(ws, '2026-11-03').map((w) => w.id)).toEqual(['tank', 'st']);
    expect(daySessions(ws, '2026-11-05')).toEqual([]);
  });
});
