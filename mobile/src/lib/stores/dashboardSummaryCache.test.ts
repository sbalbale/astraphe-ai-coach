import { beforeEach, describe, expect, it } from 'vitest';
import { setCacheOwner } from './cacheOwner';
import {
  clearDashboardSummaryCache,
  deleteCachedSummary,
  getCachedSummary,
  getCachedSummaryEntry,
  isCachedSummaryFresh,
  SUMMARY_FRESH_MS,
  setCachedSummary
} from './dashboardSummaryCache';

beforeEach(() => {
  localStorage.clear();
  clearDashboardSummaryCache();
  setCacheOwner('user-a');
});

describe('dashboard AI summary cache', () => {
  it('stores and returns a summary for the current user', () => {
    setCachedSummary('2026-12-08', 'HRV is up, go easy.');
    expect(getCachedSummary('2026-12-08')).toBe('HRV is up, go easy.');
    expect(localStorage.getItem('astraphe:dashboard-ai-summary:v4:user-a')).toContain('HRV is up');
  });

  it('never shows one user the summary of another (memo and storage)', () => {
    setCachedSummary('2026-12-08', 'A summary');
    setCacheOwner('user-b');
    expect(getCachedSummary('2026-12-08')).toBeUndefined();
    setCacheOwner('user-a');
    expect(getCachedSummary('2026-12-08')).toBe('A summary');
  });

  it('caches nothing while the user is unknown', () => {
    setCacheOwner(null);
    setCachedSummary('2026-12-08', 'x');
    expect(Object.keys(localStorage).filter((k) => k.startsWith('astraphe:dashboard-ai-summary:'))).toEqual([]);
  });

  it('clear forgets memory and storage, including the old unkeyed v3 cache', () => {
    localStorage.setItem('astraphe:dashboard-ai-summary:v3', JSON.stringify({ '2026-12-08': 'old' }));
    setCachedSummary('2026-12-08', 'A summary');
    clearDashboardSummaryCache();
    expect(getCachedSummary('2026-12-08')).toBeUndefined();
    expect(Object.keys(localStorage).filter((k) => k.startsWith('astraphe:dashboard-ai-summary:'))).toEqual([]);
  });

  it('delete removes one day from the memo', () => {
    setCachedSummary('2026-12-08', 'A summary');
    deleteCachedSummary('2026-12-08');
    expect(getCachedSummary('2026-12-08')).toBeUndefined();
  });
});

describe('isCachedSummaryFresh', () => {
  it('is fresh only for a summary this session stored from the server, within the window', () => {
    expect(isCachedSummaryFresh('2026-12-08')).toBe(false);
    setCachedSummary('2026-12-08', 'Fresh one');
    const now = Date.now();
    expect(isCachedSummaryFresh('2026-12-08', { now })).toBe(true);
    expect(isCachedSummaryFresh('2026-12-08', { now: now + SUMMARY_FRESH_MS + 1 })).toBe(false);
    expect(isCachedSummaryFresh('2026-12-09', { now })).toBe(false);
    // A forced reload finished after the summary was fetched: it's out of date.
    expect(isCachedSummaryFresh('2026-12-08', { now, notBefore: now + 1 })).toBe(false);
  });

  it('a re-stored cached value, a delete, a user switch or a reload of storage is not fresh', () => {
    setCachedSummary('2026-12-08', 'From storage', false);
    expect(isCachedSummaryFresh('2026-12-08')).toBe(false);
    setCachedSummary('2026-12-08', 'Server');
    deleteCachedSummary('2026-12-08');
    expect(isCachedSummaryFresh('2026-12-08')).toBe(false);
    setCachedSummary('2026-12-08', 'Server');
    setCacheOwner('user-b');
    expect(isCachedSummaryFresh('2026-12-08')).toBe(false);
    setCacheOwner('user-a');
    // Memo rebuilt from storage: the value is there, but its age is unknown.
    expect(getCachedSummary('2026-12-08')).toBe('Server');
    expect(isCachedSummaryFresh('2026-12-08')).toBe(false);
  });
});

describe('isCachedSummaryFresh vs in-flight requests (PR #126 review)', () => {
  it('a slow response sent before a data change is not fresh, however late it lands', () => {
    const sentAt = 1_000;
    const dataChangedAt = 1_500; // workout logged while the request was in flight
    setCachedSummary('2026-12-08', 'Pre-workout summary', sentAt); // arrives at ~3 000
    expect(isCachedSummaryFresh('2026-12-08', { now: 4_000, notBefore: dataChangedAt })).toBe(false);
    setCachedSummary('2026-12-08', 'Post-workout summary', 2_000);
    expect(isCachedSummaryFresh('2026-12-08', { now: 4_000, notBefore: dataChangedAt })).toBe(true);
  });
});

describe('the recovery row a cached summary quotes (AST-33)', () => {
  it('keeps the basis with the text, in memory and across a reload of storage', () => {
    setCachedSummary('2027-01-01', 'Recovery 76, HRV 77.', Date.now(), '2027-01-01');
    setCachedSummary('2027-01-02', 'Form is high.', Date.now(), null);
    expect(getCachedSummaryEntry('2027-01-01')).toEqual({ content: 'Recovery 76, HRV 77.', basis: '2027-01-01' });
    setCacheOwner('user-b');
    setCacheOwner('user-a');
    expect(getCachedSummaryEntry('2027-01-01')).toEqual({ content: 'Recovery 76, HRV 77.', basis: '2027-01-01' });
    expect(getCachedSummaryEntry('2027-01-02')).toEqual({ content: 'Form is high.', basis: null });
    expect(getCachedSummary('2027-01-01')).toBe('Recovery 76, HRV 77.');
  });

  it('reads a summary stored before the basis existed as of unknown basis', () => {
    clearDashboardSummaryCache(); // drop the memo, so it's rebuilt from storage
    localStorage.setItem('astraphe:dashboard-ai-summary:v4:user-a', JSON.stringify({ '2027-01-01': 'Old text' }));
    setCacheOwner('user-a');
    expect(getCachedSummaryEntry('2027-01-01')).toEqual({ content: 'Old text', basis: undefined });
  });
});
