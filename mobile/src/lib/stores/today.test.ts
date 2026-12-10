import { afterEach, describe, expect, it, vi } from 'vitest';
import { today } from './today';

afterEach(() => vi.useRealTimers());

describe('today', () => {
  it('keeps one Date all day and moves on at midnight', () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date(2026, 11, 8, 23, 58));
    const first = today.date;
    expect(today.str).toBe('2026-12-08');
    vi.setSystemTime(new Date(2026, 11, 8, 23, 59));
    expect(today.date).toBe(first);
    vi.setSystemTime(new Date(2026, 11, 9, 0, 1));
    expect(today.str).toBe('2026-12-09');
    expect(today.date).not.toBe(first);
    expect(format(today.date)).toBe('2026-12-09');
  });
});

function format(d: Date): string {
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`;
}
