import { describe, expect, it } from 'vitest';
import { liveUrl, parseDayParam, startDay, withDayParam } from './dayParam';

const now = new Date(2026, 11, 7, 9, 30); // 7 Dec 2026, local

describe('parseDayParam', () => {
  it('accepts a past or current local day', () => {
    expect(parseDayParam('2026-12-01', now)).toBe('2026-12-01');
    expect(parseDayParam('2026-12-07', now)).toBe('2026-12-07');
  });
  it('rejects future days', () => {
    expect(parseDayParam('2026-12-08', now)).toBeNull();
    expect(parseDayParam('2030-01-01', now)).toBeNull();
  });
  it('rejects garbage and impossible dates', () => {
    for (const v of [null, undefined, '', 'garbage', '2026-1-01', '2026-12-01T00:00', '2026-02-30', '2026-13-01', '2026-00-10'])
      expect(parseDayParam(v as string | null, now)).toBeNull();
  });
});

describe('withDayParam', () => {
  const base = 'http://x/recovery';
  it('sets the day and keeps other params', () => {
    expect(withDayParam(new URL(`${base}?a=1`), '2026-12-01', '2026-12-07')?.search).toBe('?a=1&day=2026-12-01');
  });
  it('drops the param for today', () => {
    expect(withDayParam(new URL(`${base}?day=2026-12-01`), '2026-12-07', '2026-12-07')?.search).toBe('');
  });
  it('returns null when nothing changes', () => {
    expect(withDayParam(new URL(base), '2026-12-07', '2026-12-07')).toBeNull();
    expect(withDayParam(new URL(`${base}?day=2026-12-01`), '2026-12-01', '2026-12-07')).toBeNull();
  });
  it('replaces a garbage param', () => {
    expect(withDayParam(new URL(`${base}?day=junk`), '2026-12-07', '2026-12-07')?.search).toBe('');
  });
});

describe('startDay', () => {
  const u = (q: string) => new URL(`http://x/sleep${q}`);
  it('prefers a valid URL day', () => {
    expect(startDay(u('?day=2026-11-30'), '2026-12-02', now)).toBe('2026-11-30');
  });
  it('falls back to today for an invalid or future URL day, ignoring the remembered day', () => {
    expect(startDay(u('?day=junk'), '2026-12-02', now)).toBe('2026-12-07');
    expect(startDay(u('?day=2027-01-01'), null, now)).toBe('2026-12-07');
  });
  it('uses the remembered day, else today, without a URL day', () => {
    expect(startDay(u(''), '2026-12-02', now)).toBe('2026-12-02');
    expect(startDay(u(''), null, now)).toBe('2026-12-07');
  });
});

describe('liveUrl', () => {
  it('reads the address bar when there is one', () => {
    const fallback = new URL('http://x/strain?day=2026-12-02');
    const got = liveUrl(fallback);
    if (typeof location === 'undefined') expect(got).toBe(fallback);
    else expect(got.href).toBe(location.href);
  });
});
