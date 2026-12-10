import { describe, expect, it } from 'vitest';
import { compareHardestFirst, compareWorkouts } from './sessionOrder';

const w = (id: string, date: string, projected_tss: number, duration_minutes: number, title = id) => ({
  id,
  date,
  title,
  projected_tss,
  duration_minutes
});

describe('compareWorkouts', () => {
  it('orders by date, then hardest first within a day', () => {
    const rows = [
      w('st', '2026-11-03', 30, 60, 'Team ST 6:50/7:50 Rink'),
      w('next', '2026-11-04', 200, 90),
      w('tank', '2026-11-03', 94, 60, 'Team Tank AT'),
      w('prev', '2026-11-02', 10, 30)
    ];
    expect(rows.sort(compareWorkouts).map((r) => r.id)).toEqual(['prev', 'tank', 'st', 'next']);
  });

  it('breaks ties by duration, then title, then id', () => {
    const rows = [w('b', '2026-11-03', 50, 40, 'Same'), w('a', '2026-11-03', 50, 40, 'Same'), w('c', '2026-11-03', 50, 60, 'Z')];
    expect(rows.sort(compareWorkouts).map((r) => r.id)).toEqual(['c', 'a', 'b']);
  });
});

describe('compareHardestFirst', () => {
  it('treats a missing TSS as 0', () => {
    expect(compareHardestFirst({ tss: null, title: 'A' }, { tss: 20, title: 'B' })).toBeGreaterThan(0);
  });
});
