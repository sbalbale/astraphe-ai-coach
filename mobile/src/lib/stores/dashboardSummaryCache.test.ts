import { beforeEach, describe, expect, it } from 'vitest';
import { setCacheOwner } from './cacheOwner';
import {
  clearDashboardSummaryCache,
  deleteCachedSummary,
  getCachedSummary,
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
