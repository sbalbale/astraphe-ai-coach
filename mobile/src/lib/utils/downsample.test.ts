import { describe, expect, it } from 'vitest';
import {
  DOWNSAMPLE_WIDTH_STEP_PX,
  downsampleTargetForWidth,
  minMaxDownsampleIndices,
} from './downsample';

function ride(n: number): { t: number[]; hr: number[] } {
  const t: number[] = [];
  const hr: number[] = [];
  for (let i = 0; i < n; i++) {
    t.push(i);
    hr.push(140 + 20 * Math.sin(i / 300) + 5 * Math.sin(i / 7));
  }
  return { t, hr };
}

function strictlyIncreasing(a: number[]): boolean {
  for (let i = 1; i < a.length; i++) if (!(a[i] > a[i - 1])) return false;
  return true;
}

describe('minMaxDownsampleIndices', () => {
  it('returns every index when the input is already small', () => {
    const { t, hr } = ride(50);
    expect(minMaxDownsampleIndices(t, [hr], 100)).toEqual(t.map((_, i) => i));
    expect(minMaxDownsampleIndices(t, [hr], 50)).toEqual(t.map((_, i) => i));
  });

  it('handles empty and single-sample input', () => {
    expect(minMaxDownsampleIndices([], [[]], 100)).toEqual([]);
    expect(minMaxDownsampleIndices([], [[]], NaN)).toEqual([]);
    expect(minMaxDownsampleIndices([0], [[1]], 100)).toEqual([0]);
  });

  it('returns every index for a NaN target, and treats tiny targets as 4', () => {
    const { t, hr } = ride(1000);
    expect(minMaxDownsampleIndices(t, [hr], NaN)).toEqual(t.map((_, i) => i));
    const idx = minMaxDownsampleIndices(t, [hr], 1);
    expect(idx.length).toBeLessThanOrEqual(4);
    expect(idx[0]).toBe(0);
    expect(idx[idx.length - 1]).toBe(999);
  });

  it('keeps only the endpoints when there are no series', () => {
    const t = Array.from({ length: 10 }, (_, i) => i);
    expect(minMaxDownsampleIndices(t, [], 20)).toEqual([0, 9]);
    expect(minMaxDownsampleIndices([5], [], 20)).toEqual([0]);
  });

  it('caps a tiny target at 2 + 2 per series (one bucket)', () => {
    const { t, hr } = ride(1000);
    const six = Array.from({ length: 6 }, (_, k) => hr.map((h) => h * (k + 1)));
    const idx = minMaxDownsampleIndices(t, six, 10);
    expect(idx.length).toBeLessThanOrEqual(2 + 2 * 6);
    expect(strictlyIncreasing(idx)).toBe(true);
  });

  it('keeps first and last, stays within budget and increasing', () => {
    const { t, hr } = ride(10_800);
    const idx = minMaxDownsampleIndices(t, [hr], 780);
    expect(idx[0]).toBe(0);
    expect(idx[idx.length - 1]).toBe(t.length - 1);
    expect(idx.length).toBeLessThanOrEqual(780);
    expect(idx.length).toBeGreaterThan(300);
    expect(strictlyIncreasing(idx)).toBe(true);
  });

  it('preserves the global min and max, including one-sample spikes', () => {
    const { t, hr } = ride(10_800);
    hr[4321] = 220;
    hr[8765] = 40;
    const idx = minMaxDownsampleIndices(t, [hr], 400);
    expect(idx).toContain(4321);
    expect(idx).toContain(8765);
    const vals = idx.map((i) => hr[i]);
    expect(Math.max(...vals)).toBe(Math.max(...hr));
    expect(Math.min(...vals)).toBe(Math.min(...hr));
  });

  it('keeps each bucket min and max so the envelope matches', () => {
    const { t, hr } = ride(10_000);
    const target = 202; // 100 buckets
    const idx = minMaxDownsampleIndices(t, [hr], target);
    const kept = new Set(idx);
    for (let b = 0; b < 100; b++) {
      let lo = -1;
      let hi = -1;
      for (let i = 1; i < t.length - 1; i++) {
        if (Math.floor(((t[i] - t[0]) / (t[t.length - 1] - t[0])) * 100) !== b) continue;
        if (lo < 0 || hr[i] < hr[lo]) lo = i;
        if (hi < 0 || hr[i] > hr[hi]) hi = i;
      }
      if (lo >= 0) expect(kept.has(lo)).toBe(true);
      if (hi >= 0) expect(kept.has(hi)).toBe(true);
    }
  });

  it('keeps a gap marker so defined() still breaks the line', () => {
    const { t, hr } = ride(10_000);
    const vals: (number | null)[] = [...hr];
    for (let i = 5000; i < 5200; i++) vals[i] = null;
    const idx = minMaxDownsampleIndices(t, [vals], 400);
    // Both edges of the gap are kept, so the drawn break matches the full-resolution one.
    expect(idx).toEqual(expect.arrayContaining([4999, 5000, 5199, 5200]));
    // No drawn segment joins a defined sample before the gap to one after it.
    for (let k = 1; k < idx.length; k++) {
      const a = idx[k - 1];
      const b = idx[k];
      expect(a < 5000 && b >= 5200).toBe(false);
    }
  });

  it('draws through sub-pixel gaps without blowing the budget', () => {
    const { t, hr } = ride(10_800);
    const vals: (number | null)[] = [...hr];
    // ~2% scattered single-sample dropouts, like a flaky cadence sensor.
    for (let i = 3; i < vals.length - 1; i += 50) vals[i] = null;
    const idx = minMaxDownsampleIndices(t, [vals], 700);
    expect(idx.length).toBeLessThanOrEqual(700);
    expect(idx.filter((i) => vals[i] == null)).toEqual([]);
  });

  it('keeps edges of leading and trailing gaps', () => {
    const { t, hr } = ride(10_000);
    const vals: (number | null)[] = [...hr];
    for (let i = 0; i < 300; i++) vals[i] = null;
    for (let i = 9700; i < 10_000; i++) vals[i] = null;
    const idx = minMaxDownsampleIndices(t, [vals], 400);
    expect(idx).toEqual(expect.arrayContaining([0, 299, 300, 9699, 9700, 9999]));
    expect(strictlyIncreasing(idx)).toBe(true);
  });

  it('buckets by x value, so a recording pause does not starve later buckets', () => {
    // 1000 samples in the first second-range, then 1000 after a long pause.
    const t: number[] = [];
    const v: number[] = [];
    for (let i = 0; i < 1000; i++) {
      t.push(i);
      v.push(i % 10);
    }
    for (let i = 0; i < 1000; i++) {
      t.push(100_000 + i);
      v.push(i % 10);
    }
    const idx = minMaxDownsampleIndices(t, [v], 100);
    expect(strictlyIncreasing(idx)).toBe(true);
    expect(idx.some((i) => i >= 1000 && i < 1999)).toBe(true);
    expect(idx.some((i) => i > 0 && i < 1000)).toBe(true);
  });

  it('returns the union over several series', () => {
    const { t, hr } = ride(5000);
    const other = hr.map((h) => -h);
    other[1234] = -1000;
    const both = minMaxDownsampleIndices(t, [hr, other], 400);
    expect(both).toContain(1234);
    expect(strictlyIncreasing(both)).toBe(true);
    expect(both.length).toBeLessThanOrEqual(400);
  });

  it('falls back to index buckets when x has no span', () => {
    const t = new Array(1000).fill(0);
    const v = t.map((_, i) => (i === 500 ? 99 : 1));
    const idx = minMaxDownsampleIndices(t, [v], 100);
    expect(idx).toContain(500);
    expect(strictlyIncreasing(idx)).toBe(true);
  });
});

describe('downsampleTargetForWidth', () => {
  it('rounds width up to the step and doubles it', () => {
    expect(downsampleTargetForWidth(342)).toBe(352 * 2);
    expect(downsampleTargetForWidth(343)).toBe(352 * 2);
    expect(downsampleTargetForWidth(0)).toBe(DOWNSAMPLE_WIDTH_STEP_PX * 2);
  });

  it('falls back to the minimum for non-finite or negative widths', () => {
    expect(downsampleTargetForWidth(NaN)).toBe(DOWNSAMPLE_WIDTH_STEP_PX * 2);
    expect(downsampleTargetForWidth(Infinity)).toBe(DOWNSAMPLE_WIDTH_STEP_PX * 2);
    expect(downsampleTargetForWidth(-50)).toBe(DOWNSAMPLE_WIDTH_STEP_PX * 2);
  });
});
