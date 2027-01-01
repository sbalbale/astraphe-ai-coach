import { beforeEach, describe, expect, it, vi } from 'vitest';

vi.mock('$app/environment', () => ({ browser: true }));
vi.mock('$lib/api', () => ({ api: { clearUserCaches: vi.fn() } }));
vi.mock('$lib/stores/athleteStore.svelte', () => ({ athleteStore: { reset: vi.fn() } }));
vi.mock('$lib/stores/trainingStore.svelte', () => ({ trainingStore: { reset: vi.fn() } }));
vi.mock('$lib/stores/planStore.svelte', () => ({ planStore: { reset: vi.fn() } }));
vi.mock('$lib/stores/bodyDate.svelte', () => ({ resetBodyDate: vi.fn() }));

import { clearProviderDataCaches, syncUserScope } from './userSession';
import { getCacheOwner, setCacheOwner } from './cacheOwner';
import { getCachedSummary, setCachedSummary } from './dashboardSummaryCache';
import { athleteStore } from '$lib/stores/athleteStore.svelte';
import { getWorkoutPlanLink, setWorkoutPlanLink } from './workoutPlanLinkCache';
import { cachedWeight, storeWeight } from './bodyCache';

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

  it("forgets the previous user's workout ↔ plan links (WorkoutPlanPanel cache)", () => {
    setCacheOwner('user-a');
    setWorkoutPlanLink('a-workout', { at: Date.now(), data: null, structure: [] });
    expect(syncUserScope('user-b')).toBe(true);
    expect(getWorkoutPlanLink('a-workout')).toBeUndefined();
  });

  it('forgets workout ↔ plan links on sign-out', () => {
    setCacheOwner('user-a');
    setWorkoutPlanLink('a-workout', { at: Date.now(), data: null, structure: [] });
    syncUserScope(null);
    expect(getWorkoutPlanLink('a-workout')).toBeUndefined();
  });

  it('keeps workout ↔ plan links when the same user comes back', () => {
    setCacheOwner('user-a');
    setWorkoutPlanLink('a-workout', { at: Date.now(), data: null, structure: [] });
    syncUserScope('user-a');
    expect(getWorkoutPlanLink('a-workout')).toBeDefined();
  });

  it('keeps the cache when the same user comes back', () => {
    setCacheOwner('user-a');
    setCachedSummary('2026-12-08', 'A');
    expect(syncUserScope('user-a')).toBe(false);
    expect(getCachedSummary('2026-12-08')).toBe('A');
    expect(athleteStore.reset).not.toHaveBeenCalled();
  });
});

describe('clearProviderDataCaches', () => {
  it('forgets the caches built from deleted provider data, for the same user', () => {
    setCacheOwner('user-a');
    setCachedSummary('2026-12-30', 'Garmin says you slept well');
    setWorkoutPlanLink('g-workout', { at: Date.now(), data: null, structure: [] });
    storeWeight({ today: '2026-12-30', entries: [], goal_weight_kg: null, ftp_watts: null, measurement_units: null });
    clearProviderDataCaches();
    expect(getCachedSummary('2026-12-30')).toBeUndefined();
    expect(getWorkoutPlanLink('g-workout')).toBeUndefined();
    expect(cachedWeight()).toBeNull();
    // Still the same user: nothing else is reset.
    expect(getCacheOwner()).toBe('user-a');
    expect(athleteStore.reset).not.toHaveBeenCalled();
  });
});
