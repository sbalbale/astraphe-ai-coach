import { describe, expect, it } from 'vitest';
import { sameData } from './sameData';

describe('sameData', () => {
  it('compares JSON-shaped values structurally', () => {
    expect(sameData({ a: 1, b: [1, { c: 'x' }] }, { b: [1, { c: 'x' }], a: 1 })).toBe(true);
    expect(sameData([1, 2], [1, 2])).toBe(true);
    expect(sameData(null, null)).toBe(true);
    expect(sameData(NaN, NaN)).toBe(true);
  });
  it('spots any difference', () => {
    expect(sameData({ a: 1 }, { a: 2 })).toBe(false);
    expect(sameData({ a: 1 }, { a: 1, b: 2 })).toBe(false);
    expect(sameData({ a: 1, b: undefined }, { a: 1 })).toBe(false);
    expect(sameData([1, 2], [1, 2, 3])).toBe(false);
    expect(sameData([1], { 0: 1 })).toBe(false);
    expect(sameData(null, {})).toBe(false);
    expect(sameData('1', 1)).toBe(false);
  });
  it('catches an edited workout row with the same id and start', () => {
    const before = [{ id: 'w1', started_at: '2026-06-01T10:00:00Z', rpe: 5 }];
    const after = [{ id: 'w1', started_at: '2026-06-01T10:00:00Z', rpe: 7 }];
    expect(sameData(before, after)).toBe(false);
  });
});

describe('sameData (non-JSON objects)', () => {
  it('never treats distinct Dates/Maps/Sets as equal', () => {
    expect(sameData(new Date(0), new Date(1))).toBe(false);
    expect(sameData(new Map([[1, 1]]), new Map())).toBe(false);
    expect(sameData({ d: new Set([1]) }, { d: new Set([2]) })).toBe(false);
  });
});
