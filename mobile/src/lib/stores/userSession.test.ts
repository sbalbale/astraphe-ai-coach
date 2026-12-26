import { beforeEach, describe, expect, it, vi } from 'vitest';

vi.mock('$app/environment', () => ({ browser: true }));
vi.mock('$lib/api', () => ({ api: { clearUserCaches: vi.fn() } }));
vi.mock('$lib/stores/athleteStore.svelte', () => ({ athleteStore: { reset: vi.fn() } }));
vi.mock('$lib/stores/trainingStore.svelte', () => ({ trainingStore: { reset: vi.fn() } }));
vi.mock('$lib/stores/planStore.svelte', () => ({ planStore: { reset: vi.fn() } }));
vi.mock('$lib/stores/bodyDate.svelte', () => ({ resetBodyDate: vi.fn() }));

import { syncUserScope } from './userSession';
import { getCacheOwner, setCacheOwner } from './cacheOwner';
import { getCachedSummary, setCachedSummary } from './dashboardSummaryCache';
import { athleteStore } from '$lib/stores/athleteStore.svelte';

beforeEach(() => {
  localStorage.clear();
  setCacheOwner(null);
  vi.mocked(athleteStore.reset).mockClear();
});

describe('syncUserScope', () => {
  it('clears the previous user on startup when another account signs in', () => {
    // A was signed in, their session ended outside the app; the page reloads.
    setCacheOwner('user-a');
    setCachedSummary('2026-12-08', "A's readiness and HRV");
    localStorage.setItem('astraphe:workout-detail:v3:user-a', '{}');

    expect(syncUserScope('user-b')).toBe(true);
    expect(getCacheOwner()).toBe('user-b');
    expect(getCachedSummary('2026-12-08')).toBeUndefined();
    expect(Object.keys(localStorage).filter((k) => k.startsWith('astraphe:workout-detail:') || k.startsWith('astraphe:dashboard-ai-summary:'))).toEqual([]);
    expect(athleteStore.reset).toHaveBeenCalled();
  });

  it('clears on sign-out', () => {
    setCacheOwner('user-a');
    setCachedSummary('2026-12-08', 'A');
    expect(syncUserScope(null)).toBe(true);
    expect(getCacheOwner()).toBeNull();
    expect(localStorage.getItem('astraphe:cache-owner')).toBeNull();
  });

  it('keeps the cache when the same user comes back', () => {
    setCacheOwner('user-a');
    setCachedSummary('2026-12-08', 'A');
    expect(syncUserScope('user-a')).toBe(false);
    expect(getCachedSummary('2026-12-08')).toBe('A');
    expect(athleteStore.reset).not.toHaveBeenCalled();
  });
});
