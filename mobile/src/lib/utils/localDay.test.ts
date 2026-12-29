import { describe, expect, it } from 'vitest';
import { format } from 'date-fns';
import { groupByLocalDay, indexByDate, localDay, newestByStart } from './localDay';

describe('localDay', () => {
  it('uses the local calendar day of a timestamp, not the UTC one', () => {
    const ts = '2026-11-03T01:30:00Z'; // evening of Nov 2 in the Americas
    expect(localDay(ts)).toBe(format(new Date(ts), 'yyyy-MM-dd'));
  });
  it('keeps plain dates and rejects junk', () => {
    expect(localDay('2026-11-02')).toBe('2026-11-02');
    expect(localDay('')).toBe('');
    expect(localDay(null)).toBe('');
    expect(localDay('nope')).toBe('');
  });
});

describe('groupByLocalDay / indexByDate / newestByStart', () => {
  const ws = [
    { id: 'a', started_at: '2026-11-03T15:00:00Z' },
    { id: 'b', started_at: '2026-11-03T09:00:00Z' },
    { id: 'c', started_at: '2026-11-01T12:00:00Z' },
    { id: 'd', started_at: null },
    { id: 'e', started_at: 'junk' }
  ];

  it('buckets workouts by local day, keeping list order, like filtering per day', () => {
    const m = groupByLocalDay(ws);
    for (const day of ['2026-11-01', '2026-11-02', '2026-11-03', '2026-11-04']) {
      const viaFilter = ws.filter((w) => localDay(w.started_at) === day);
      expect(m.get(day) ?? []).toEqual(viaFilter);
    }
    expect([...m.values()].flat()).toHaveLength(3);
    expect(groupByLocalDay(undefined).size).toBe(0);
  });

  it('indexes rows by date, first row per day wins (as .find)', () => {
    const rows = [{ date: '2026-11-01', v: 1 }, { date: '2026-11-01', v: 2 }, { date: '2026-11-02T00:00:00', v: 3 }, { date: null }];
    const m = indexByDate(rows);
    expect(m.get('2026-11-01')?.v).toBe(1);
    expect(m.get('2026-11-02')?.v).toBe(3);
    expect(m.size).toBe(2);
  });

  it('finds the newest workout in one pass, across offset spellings', () => {
    expect(newestByStart(ws)?.id).toBe('a');
    expect(
      newestByStart([
        { id: 'z', started_at: '2026-11-03T15:00:00Z' },
        { id: 'p', started_at: '2026-11-03T15:00:00.500+00:00' },
        { id: 'o', started_at: '2026-11-03T16:30:00+02:00' }
      ])?.id
    ).toBe('p');
    expect(newestByStart([])).toBeUndefined();
    expect(newestByStart([{ id: 'x', started_at: null }])?.id).toBe('x');
  });

  it('matches the old sort-based pick on random data', () => {
    const rows = Array.from({ length: 300 }, (_, i) => ({
      id: String(i),
      started_at: new Date(Date.UTC(2026, 0, 1) + Math.floor(Math.random() * 3e10)).toISOString()
    }));
    const viaSort = [...rows].sort((a, b) => new Date(b.started_at).getTime() - new Date(a.started_at).getTime())[0];
    expect(newestByStart(rows)?.started_at).toBe(viaSort.started_at);
  });
});
