import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

// vi.mock() factories are hoisted above all top-level code, so any variables they
// reference must be created via vi.hoisted() to avoid a temporal-dead-zone error.
const authStoreMock = vi.hoisted(() => ({ user: { id: 'ath-1' } as { id: string } | null, premium: true }));
vi.mock('./authStore.svelte', () => ({ authStore: authStoreMock }));

const apiMock = vi.hoisted(() => ({
  getAthleteState: vi.fn(),
  getAthleteProfile: vi.fn(),
  getSyncStatus: vi.fn(),
  getAthleteMetrics: vi.fn(),
  getBiometricsPage: vi.fn(),
  getPlan: vi.fn(),
  getCompletedWorkouts: vi.fn(),
  patchAthleteProfile: vi.fn(),
  deleteAthleteAccount: vi.fn(),
  deleteWorkout: vi.fn(),
  post: vi.fn(),
  updateWorkout: vi.fn(),
  unlinkIntegration: vi.fn()
}));
vi.mock('../api', () => ({ api: apiMock }));

import { athleteStore } from './athleteStore.svelte';
import { ApiError } from '../apiError';
import { localDay } from '../utils/localDay';

const CACHE_KEY = 'astraphe:athlete-cache:v2';

// The store's fetchAll() fires an unawaited updateProfile() call whenever the fetched
// profile's timezone_offset_min disagrees with the device's current offset -- match it
// by default so tests aren't surprised by that extra (unmocked-by-default) network call.
const CURRENT_TZ_OFFSET_MIN = -new Date().getTimezoneOffset();

function resolveAllTier1(overrides: Partial<Record<keyof typeof apiMock, unknown>> = {}) {
  apiMock.getAthleteState.mockResolvedValue(
    overrides.getAthleteState ?? { ctl: 50, atl: 40, tsb: 10, readiness_score: 70, hrv_rmssd: 55, sleep_hours: 7 }
  );
  apiMock.getAthleteProfile.mockResolvedValue(
    overrides.getAthleteProfile ?? { id: 'ath-1', timezone_offset_min: CURRENT_TZ_OFFSET_MIN }
  );
  apiMock.getSyncStatus.mockResolvedValue(overrides.getSyncStatus ?? { integrations: {} });
}

function resolveAllTier2(overrides: Partial<Record<keyof typeof apiMock, unknown>> = {}) {
  apiMock.getAthleteMetrics.mockResolvedValue(overrides.getAthleteMetrics ?? { ctl_trend: [] });
  apiMock.getBiometricsPage.mockResolvedValue(overrides.getBiometricsPage ?? { series: [], page: {} });
  apiMock.getPlan.mockResolvedValue(overrides.getPlan ?? { plan: [] });
  apiMock.getCompletedWorkouts.mockResolvedValue(overrides.getCompletedWorkouts ?? []);
}

beforeEach(() => {
  localStorage.clear();
  authStoreMock.user = { id: 'ath-1' };
  authStoreMock.premium = true;
  Object.values(apiMock).forEach((fn) => fn.mockReset());
  // Safety net: fetchAll()'s fire-and-forget timezone-sync call hits this even when
  // a test's profile mock matches the current offset (e.g. background-refresh races),
  // so give it a harmless default rather than an unhandled-rejection-prone undefined.
  apiMock.patchAthleteProfile.mockResolvedValue({ ok: true, data: { status: 'success' } });
  athleteStore.reset();
  athleteStore.loading = false;
  // reset() clears initialLoadDone but not the private dedup flags; a fresh
  // fetchAll() in each test should still take the "full fetch" branch since
  // initialLoadDone is false after reset().
});

afterEach(() => {
  vi.restoreAllMocks();
});

describe('update / reset', () => {
  it('update only overwrites provided fields', () => {
    athleteStore.update({ ctl: 42 });
    expect(athleteStore.ctl).toBe(42);
    expect(athleteStore.atl).toBe(0);
  });

  it('reset clears state and the localStorage cache', () => {
    athleteStore.update({ ctl: 42 });
    athleteStore.profile = { id: 'x' };
    localStorage.setItem(CACHE_KEY, '{}');
    athleteStore.reset();
    expect(athleteStore.ctl).toBe(0);
    expect(athleteStore.profile).toBeNull();
    expect(localStorage.getItem(CACHE_KEY)).toBeNull();
  });
});

describe('fetchAll (full fetch path)', () => {
  it('populates tier-1 fields and completes tier-2 in the background', async () => {
    resolveAllTier1();
    const today = new Date().toISOString().slice(0, 10);
    resolveAllTier2({
      getBiometricsPage: {
        series: [
          {
            date: today,
            readiness_score: 80,
            recovery_score: 80,
            hrv_rmssd: 60,
            sleep_duration_min: 420
          }
        ],
        page: {}
      }
    });
    await athleteStore.fetchAll();
    expect(athleteStore.ctl).toBe(50);
    expect(athleteStore.initialLoadDone).toBe(true);
    expect(athleteStore.loading).toBe(false);

    await vi.waitFor(() => expect(athleteStore.metrics).toEqual({ ctl_trend: [] }));
    expect(athleteStore.readiness).toBe(80);
    expect(athleteStore.plan).toEqual({ plan: [] });
  });

  it('skips the premium-only legacy plan request for free accounts', async () => {
    authStoreMock.premium = false;
    resolveAllTier1();
    resolveAllTier2();
    await athleteStore.fetchAll();
    await vi.waitFor(() => expect(athleteStore.metrics).toEqual({ ctl_trend: [] }));
    expect(apiMock.getPlan).not.toHaveBeenCalled();
    expect(athleteStore.plan).toBeNull();
  });

  it('is a no-op re-entrant call while already loading', async () => {
    let resolveState: (v: unknown) => void;
    apiMock.getAthleteState.mockReturnValue(
      new Promise((resolve) => {
        resolveState = resolve;
      })
    );
    apiMock.getAthleteProfile.mockResolvedValue(null);
    apiMock.getSyncStatus.mockResolvedValue(null);
    resolveAllTier2();

    const first = athleteStore.fetchAll();
    const second = athleteStore.fetchAll(); // should return immediately (this.loading is true)
    await second;
    resolveState!({ ctl: 1, atl: 1, tsb: 1 });
    await first;
    expect(athleteStore.ctl).toBe(1);
  });

  it('handles partial API failures via Promise.allSettled without throwing', async () => {
    apiMock.getAthleteState.mockRejectedValue(new Error('state failed'));
    apiMock.getAthleteProfile.mockResolvedValue({ id: 'ath-1' });
    apiMock.getSyncStatus.mockResolvedValue(null);
    resolveAllTier2();
    await athleteStore.fetchAll();
    expect(athleteStore.ctl).toBe(0); // state never applied
    expect(athleteStore.profile).toEqual({ id: 'ath-1' });
    expect(athleteStore.initialLoadDone).toBe(true);
  });

  it('swallows an unexpected error and still marks the load done', async () => {
    apiMock.getAthleteState.mockImplementation(() => {
      throw new Error('synchronous throw');
    });
    apiMock.getAthleteProfile.mockResolvedValue(null);
    apiMock.getSyncStatus.mockResolvedValue(null);
    await athleteStore.fetchAll();
    expect(athleteStore.loading).toBe(false);
    expect(athleteStore.initialLoadDone).toBe(true);
  });
});

describe('fetchAll (cache hydration + SWR background refresh)', () => {
  it('hydrates synchronously from a fresh cache entry for the current athlete', async () => {
    localStorage.setItem(
      CACHE_KEY,
      JSON.stringify({
        athleteId: 'ath-1',
        savedAt: Date.now(),
        ctl: 77,
        atl: 0,
        tsb: 0,
        readiness: 0,
        hrv: 0,
        sleep: 0,
        recent_tss: 0,
        days_on_platform: 0,
        profile: { id: 'ath-1' },
        syncStatus: null,
        metrics: null,
        biometrics: null,
        plan: null,
        workouts: []
      })
    );
    // Background refresh triggers because staleness > 60s (never refreshed yet);
    // resolve it harmlessly.
    resolveAllTier1();
    resolveAllTier2();
    await athleteStore.fetchAll();
    expect(athleteStore.ctl).toBe(77);
    expect(athleteStore.initialLoadDone).toBe(true);
  });

  it('ignores a cache entry for a different athlete', async () => {
    localStorage.setItem(
      CACHE_KEY,
      JSON.stringify({ athleteId: 'other-athlete', savedAt: Date.now(), ctl: 999 })
    );
    resolveAllTier1();
    resolveAllTier2();
    await athleteStore.fetchAll();
    expect(athleteStore.ctl).toBe(50); // came from the network fetch, not the mismatched cache
  });

  it('ignores an expired cache entry', async () => {
    localStorage.setItem(
      CACHE_KEY,
      JSON.stringify({ athleteId: 'ath-1', savedAt: Date.now() - 25 * 60 * 60 * 1000, ctl: 999 })
    );
    resolveAllTier1();
    resolveAllTier2();
    await athleteStore.fetchAll();
    expect(athleteStore.ctl).toBe(50);
  });

  it('force=true bypasses the SWR background path and does a full fetch', async () => {
    resolveAllTier1();
    resolveAllTier2();
    await athleteStore.fetchAll(); // establishes initialLoadDone
    apiMock.getAthleteState.mockClear();
    resolveAllTier1({ getAthleteState: { ctl: 61, atl: 1, tsb: 1 } });
    await athleteStore.fetchAll(true);
    expect(apiMock.getAthleteState).toHaveBeenCalled();
    expect(athleteStore.ctl).toBe(61);
  });
});

describe('loadMoreBiometrics', () => {
  it('returns false when there is no more data', async () => {
    athleteStore.biometrics = { series: [], page: { has_more: false } };
    expect(await athleteStore.loadMoreBiometrics()).toBe(false);
  });

  it('merges the next page into the existing series', async () => {
    athleteStore.biometrics = {
      series: [{ date: '2026-05-20' }],
      page: { has_more: true, next_before: '2026-05-19' },
      hrvData: [],
      sleepData: [],
      sleepScores: []
    };
    apiMock.getBiometricsPage.mockResolvedValue({
      series: [{ date: '2026-05-19' }],
      page: { has_more: false },
      hrvData: [],
      sleepData: [],
      sleepScores: []
    });
    const result = await athleteStore.loadMoreBiometrics();
    expect(result).toBe(true);
    expect(athleteStore.biometrics.series).toHaveLength(2);
  });

  it('returns false when the next page has no series', async () => {
    athleteStore.biometrics = { series: [], page: { has_more: true, next_before: 'x' } };
    apiMock.getBiometricsPage.mockResolvedValue({ series: [] });
    expect(await athleteStore.loadMoreBiometrics()).toBe(false);
  });

  it('returns false and logs on a fetch error', async () => {
    athleteStore.biometrics = { series: [], page: { has_more: true, next_before: 'x' } };
    apiMock.getBiometricsPage.mockRejectedValue(new Error('boom'));
    expect(await athleteStore.loadMoreBiometrics()).toBe(false);
  });

  it('short-circuits when already loading more', async () => {
    athleteStore.biometricsLoadingMore = true;
    expect(await athleteStore.loadMoreBiometrics()).toBe(false);
    expect(apiMock.getBiometricsPage).not.toHaveBeenCalled();
  });
});

describe('updateProfile', () => {
  it('throws the server message on failure', async () => {
    apiMock.patchAthleteProfile.mockResolvedValue({ ok: false, error: 'Invalid FTP' });
    await expect(athleteStore.updateProfile({ ftp_watts: -1 })).rejects.toThrow('Invalid FTP');
  });

  it('refetches the profile and persists cache on success', async () => {
    apiMock.patchAthleteProfile.mockResolvedValue({ ok: true, data: { status: 'success' } });
    apiMock.getAthleteProfile.mockResolvedValue({ id: 'ath-1', display_name: 'Sean' });
    await expect(athleteStore.updateProfile({ display_name: 'Sean' })).resolves.toBeUndefined();
    expect(athleteStore.profile).toEqual({ id: 'ath-1', display_name: 'Sean' });
  });

  it('throws when the save succeeds but the server reports non-success status', async () => {
    apiMock.patchAthleteProfile.mockResolvedValue({ ok: true, data: { status: 'pending' } });
    await expect(athleteStore.updateProfile({})).rejects.toBeInstanceOf(ApiError);
  });
});

describe('deleteAccount', () => {
  it('resolves on success status', async () => {
    apiMock.deleteAthleteAccount.mockResolvedValue({ status: 'success' });
    await expect(athleteStore.deleteAccount()).resolves.toBeUndefined();
  });
  it('throws otherwise', async () => {
    apiMock.deleteAthleteAccount.mockRejectedValue(new ApiError('Server says no', 500));
    await expect(athleteStore.deleteAccount()).rejects.toThrow('Server says no');
    apiMock.deleteAthleteAccount.mockResolvedValue({ status: 'error' });
    await expect(athleteStore.deleteAccount()).rejects.toBeInstanceOf(ApiError);
  });
});

describe('deleteWorkout', () => {
  it('removes the workout locally and persists cache on success', async () => {
    athleteStore.workouts = [{ id: 'w1' }, { id: 'w2' }];
    apiMock.deleteWorkout.mockResolvedValue({ status: 'success' });
    await athleteStore.deleteWorkout('w1');
    expect(athleteStore.workouts.map((w: any) => w.id)).toEqual(['w2']);
  });

  it('throws without mutating state on failure', async () => {
    athleteStore.workouts = [{ id: 'w1' }];
    apiMock.deleteWorkout.mockRejectedValue(new ApiError("Couldn't delete the workout. Try again.", 500));
    await expect(athleteStore.deleteWorkout('w1')).rejects.toThrow("Couldn't delete");
    expect(athleteStore.workouts).toHaveLength(1);
  });
});

describe('addWorkout / updateWorkout / addSleep', () => {
  it('addWorkout posts and refetches on success', async () => {
    apiMock.post.mockResolvedValue({ id: 'new' });
    resolveAllTier1();
    resolveAllTier2();
    await expect(athleteStore.addWorkout({ sport: 'run' })).resolves.toBeUndefined();
    expect(apiMock.getAthleteState).toHaveBeenCalled();
  });

  it('addWorkout throws without refetching when the post fails', async () => {
    apiMock.post.mockRejectedValue(new ApiError('Duration is required', 422));
    await expect(athleteStore.addWorkout({ sport: 'run' })).rejects.toThrow('Duration is required');
    expect(apiMock.getAthleteState).not.toHaveBeenCalled();
  });

  it('updateWorkout returns the updated workout on success', async () => {
    apiMock.updateWorkout.mockResolvedValue({ status: 'success', workout: { id: 'w1' } });
    resolveAllTier1();
    resolveAllTier2();
    const result = await athleteStore.updateWorkout('w1', { title: 'x' });
    expect(result).toEqual({ id: 'w1' });
  });

  it('updateWorkout returns true when the server omits the workout payload', async () => {
    apiMock.updateWorkout.mockResolvedValue({ status: 'success' });
    resolveAllTier1();
    resolveAllTier2();
    const result = await athleteStore.updateWorkout('w1', { title: 'x' });
    expect(result).toBe(true);
  });

  it('updateWorkout throws on failure', async () => {
    apiMock.updateWorkout.mockResolvedValue({ status: 'error' });
    await expect(athleteStore.updateWorkout('w1', {})).rejects.toBeInstanceOf(ApiError);
    apiMock.updateWorkout.mockRejectedValue(new ApiError('Bad date', 422));
    await expect(athleteStore.updateWorkout('w1', {})).rejects.toThrow('Bad date');
  });

  it('addSleep posts and refetches on success', async () => {
    apiMock.post.mockResolvedValue({ ok: true });
    resolveAllTier1();
    resolveAllTier2();
    await expect(athleteStore.addSleep({ date: '2026-05-20' })).resolves.toBeUndefined();
  });

  it('addSleep throws when the post fails', async () => {
    apiMock.post.mockRejectedValue(new ApiError("Couldn't save your sleep. Try again.", 500));
    await expect(athleteStore.addSleep({})).rejects.toThrow("Couldn't save your sleep");
  });
});

describe('unlinkIntegration', () => {
  it('refreshes sync status on success and returns the response', async () => {
    apiMock.unlinkIntegration.mockResolvedValue({ status: 'success' });
    apiMock.getSyncStatus.mockResolvedValue({ integrations: { strava: { connected: false } } });
    resolveAllTier1({ getSyncStatus: { integrations: { strava: { connected: false } } } });
    resolveAllTier2();
    await expect(athleteStore.unlinkIntegration('strava')).resolves.toEqual({ status: 'success' });
    expect(athleteStore.syncStatus).toEqual({ integrations: { strava: { connected: false } } });
  });

  it('drops the cached data after an unlink that deleted it, and reloads', async () => {
    athleteStore.workouts = [{ id: 'g1', source: 'garmin', started_at: '2026-12-30T08:00:00Z' }];
    athleteStore.biometrics = { series: [{ date: '2026-12-30', resting_hr: 50 }], page: {} } as any;
    athleteStore.initialLoadDone = true;
    localStorage.setItem(CACHE_KEY, JSON.stringify({ athleteId: 'ath-1', savedAt: Date.now(), workouts: [{ id: 'g1' }] }));
    apiMock.unlinkIntegration.mockResolvedValue({ status: 'success', purged: true, kept_history: true });
    resolveAllTier1({ getSyncStatus: { integrations: { garmin: { connected: false } } } });
    resolveAllTier2({ getCompletedWorkouts: [] });

    const res = await athleteStore.unlinkIntegration('garmin');
    expect(res.kept_history).toBe(true);
    // Dropped at once (not merged into the next refresh), and the persisted copy is gone.
    expect(athleteStore.workouts).toEqual([]);
    expect(athleteStore.biometrics).toBeNull();
    expect(localStorage.getItem(CACHE_KEY)).toBeNull();
    // And reloaded.
    await vi.waitFor(() => expect(apiMock.getAthleteState).toHaveBeenCalled());
  });

  it('keeps the data when a Garmin password-login session is unlinked (nothing purged)', async () => {
    athleteStore.workouts = [{ id: 'g1', source: 'garmin', started_at: '2026-12-30T08:00:00Z' }];
    athleteStore.initialLoadDone = true;
    apiMock.unlinkIntegration.mockResolvedValue({ status: 'success', purged: false });
    apiMock.getSyncStatus.mockResolvedValue({ integrations: { garmin: { connected: false } } });
    await athleteStore.unlinkIntegration('garmin');
    expect(athleteStore.workouts).toHaveLength(1);
    expect(apiMock.getAthleteState).not.toHaveBeenCalled();
  });

  it('throws on failure', async () => {
    apiMock.unlinkIntegration.mockRejectedValue(new ApiError("Couldn't disconnect. Try again.", 500));
    await expect(athleteStore.unlinkIntegration('strava')).rejects.toThrow("Couldn't disconnect");
    apiMock.unlinkIntegration.mockResolvedValue({ status: 'error' });
    await expect(athleteStore.unlinkIntegration('strava')).rejects.toBeInstanceOf(ApiError);
  });
});


describe('refreshProfile', () => {
  it('replaces the cached profile with the API copy', async () => {
    athleteStore.profile = { id: 'ath-1', ftp_watts: 280 } as any;
    apiMock.getAthleteProfile.mockResolvedValue({ id: 'ath-1', ftp_watts: 295 });
    await expect(athleteStore.refreshProfile()).resolves.toBe(true);
    expect((athleteStore.profile as any).ftp_watts).toBe(295);
  });

  it('keeps the current profile when the API returns nothing or throws', async () => {
    athleteStore.profile = { id: 'ath-1', ftp_watts: 280 } as any;
    apiMock.getAthleteProfile.mockResolvedValue(null);
    await expect(athleteStore.refreshProfile()).resolves.toBe(false);
    apiMock.getAthleteProfile.mockRejectedValue(new Error('down'));
    await expect(athleteStore.refreshProfile()).resolves.toBe(false);
    expect((athleteStore.profile as any).ftp_watts).toBe(280);
  });
});

describe('updateProfile weight', () => {
  it('reloads biometrics after saving a weight', async () => {
    apiMock.patchAthleteProfile.mockResolvedValue({ ok: true, data: { status: 'success' } });
    apiMock.getAthleteProfile.mockResolvedValue({ id: 'ath-1', weight_kg: 83.91 });
    apiMock.getBiometricsPage.mockResolvedValue({ series: [{ date: '2026-11-02', weight_kg: 83.91 }] });
    apiMock.getBiometricsPage.mockClear();
    await expect(athleteStore.updateProfile({ weight_kg: 83.91 })).resolves.toBeUndefined();
    expect(apiMock.getBiometricsPage).toHaveBeenCalledTimes(1);
    expect(athleteStore.biometrics.series[0].weight_kg).toBe(83.91);
  });

  it('does not reload biometrics for other fields', async () => {
    apiMock.patchAthleteProfile.mockResolvedValue({ ok: true, data: { status: 'success' } });
    apiMock.getAthleteProfile.mockResolvedValue({ id: 'ath-1' });
    apiMock.getBiometricsPage.mockClear();
    await athleteStore.updateProfile({ display_name: 'Sean' });
    expect(apiMock.getBiometricsPage).not.toHaveBeenCalled();
  });
});

describe('sign-out while loading (shared device)', () => {
  it("never lets the previous user's late responses land after reset()", async () => {
    let releaseState!: (v: unknown) => void;
    apiMock.getAthleteState.mockReturnValue(new Promise((r) => (releaseState = r)));
    apiMock.getAthleteProfile.mockResolvedValue({ id: 'ath-1', display_name: 'User A', timezone_offset_min: CURRENT_TZ_OFFSET_MIN });
    apiMock.getSyncStatus.mockResolvedValue({ integrations: {} });
    resolveAllTier2({ getCompletedWorkouts: [{ id: 'a-workout' }] });

    const pending = athleteStore.fetchAll();
    // User A signs out, user B signs in before A's responses arrive.
    athleteStore.reset();
    authStoreMock.user = { id: 'ath-2' };
    releaseState({ ctl: 99 });
    await pending;
    await new Promise((r) => setTimeout(r, 0));

    expect(athleteStore.profile).toBeNull();
    expect(athleteStore.ctl).toBe(0);
    expect(athleteStore.workouts).toEqual([]);
    expect(localStorage.getItem(CACHE_KEY)).toBeNull();
    expect(athleteStore.loading).toBe(false); // B's own fetchAll isn't blocked
  });

  it('queues a forced refresh requested while a load is running', async () => {
    resolveAllTier1();
    resolveAllTier2();
    const first = athleteStore.fetchAll();
    void athleteStore.fetchAll(true); // e.g. a workout was just added
    await first;
    await new Promise((r) => setTimeout(r, 0));
    expect(apiMock.getAthleteState).toHaveBeenCalledTimes(2);
  });
});

describe('stale responses vs saves', () => {
  it('a refresh that started before a profile save does not undo it', async () => {
    let releaseProfile!: (v: unknown) => void;
    apiMock.getAthleteState.mockResolvedValue({ ctl: 1 });
    apiMock.getAthleteProfile.mockReturnValueOnce(new Promise((r) => (releaseProfile = r)));
    apiMock.getSyncStatus.mockResolvedValue({ integrations: {} });
    resolveAllTier2();

    const load = athleteStore.fetchAll(); // starts reading the *old* profile
    apiMock.patchAthleteProfile.mockResolvedValue({ ok: true, data: { status: 'success' } });
    apiMock.getAthleteProfile.mockResolvedValue({ id: 'ath-1', weight_kg: 83.91, timezone_offset_min: CURRENT_TZ_OFFSET_MIN });
    await athleteStore.updateProfile({ weight_kg: 83.91 });
    expect(athleteStore.profile.weight_kg).toBe(83.91);

    releaseProfile({ id: 'ath-1', weight_kg: 85.05, timezone_offset_min: CURRENT_TZ_OFFSET_MIN }); // old value arrives late
    await load;
    expect(athleteStore.profile.weight_kg).toBe(83.91);
  });
});

describe('loading older history on demand', () => {
  it('pages older workouts back to the requested day, then stops', async () => {
    // Newest 200 reach back to 2026-06-13: a view of early June asks for more.
    athleteStore.workouts = [{ id: 'a', started_at: '2026-06-13T10:00:00Z' }];
    athleteStore.workoutsComplete = false;
    apiMock.getCompletedWorkouts.mockReset();
    apiMock.getCompletedWorkouts.mockResolvedValueOnce([{ id: 'b', started_at: '2026-06-01T09:00:00Z' }, { id: 'a', started_at: '2026-06-13T10:00:00Z' }]);
    await athleteStore.ensureWorkoutsFrom('2026-06-02');
    expect(apiMock.getCompletedWorkouts).toHaveBeenCalledWith(200, '2026-06-13T10:00:00Z');
    expect(athleteStore.workouts.map((w) => w.id)).toEqual(['a', 'b']); // no duplicate
    expect(athleteStore.workoutsComplete).toBe(true); // a short page means the end
    await athleteStore.ensureWorkoutsFrom('2026-01-01');
    expect(apiMock.getCompletedWorkouts).toHaveBeenCalledTimes(1);
  });

  it("doesn't fetch when the loaded workouts already reach the day", async () => {
    athleteStore.workouts = [{ id: 'a', started_at: '2026-05-01T10:00:00Z' }];
    athleteStore.workoutsComplete = false;
    apiMock.getCompletedWorkouts.mockReset();
    await athleteStore.ensureWorkoutsFrom('2026-06-01');
    expect(apiMock.getCompletedWorkouts).not.toHaveBeenCalled();
  });

  it('loads biometrics pages until the series reaches the day', async () => {
    athleteStore.biometrics = {
      series: [{ date: '2026-09-06' }],
      page: { has_more: true, next_before: '2026-09-05' },
      hrvData: [], sleepData: [], sleepScores: []
    };
    apiMock.getBiometricsPage.mockReset();
    apiMock.getBiometricsPage.mockResolvedValueOnce({
      series: [{ date: '2026-07-08' }],
      page: { has_more: true, next_before: '2026-07-07' },
      hrvData: [], sleepData: [], sleepScores: []
    });
    await athleteStore.ensureBiometricsFrom('2026-08-01');
    expect(apiMock.getBiometricsPage).toHaveBeenCalledTimes(1);
    expect(athleteStore.biometrics.series[0].date).toBe('2026-07-08');
  });
});

describe('per-endpoint staleness (SWR path)', () => {
  const calls = () => ({
    state: apiMock.getAthleteState.mock.calls.length,
    profile: apiMock.getAthleteProfile.mock.calls.length,
    sync: apiMock.getSyncStatus.mock.calls.length,
    metrics: apiMock.getAthleteMetrics.mock.calls.length,
    biometrics: apiMock.getBiometricsPage.mock.calls.length,
    plan: apiMock.getPlan.mock.calls.length,
    workouts: apiMock.getCompletedWorkouts.mock.calls.length
  });

  beforeEach(() => {
    vi.useFakeTimers();
    resolveAllTier1();
    resolveAllTier2();
  });
  afterEach(() => {
    vi.useRealTimers();
  });

  it('refreshes only the endpoints whose window has passed', async () => {
    await athleteStore.fetchAll();
    await vi.advanceTimersByTimeAsync(0);
    expect(calls()).toEqual({ state: 1, profile: 1, sync: 1, metrics: 1, biometrics: 1, plan: 1, workouts: 1 });

    // Within every window: nothing is sent.
    await vi.advanceTimersByTimeAsync(30_000);
    await athleteStore.fetchAll();
    await vi.advanceTimersByTimeAsync(0);
    expect(calls().state).toBe(1);

    // 90 s: only state (60 s window).
    await vi.advanceTimersByTimeAsync(60_000);
    await athleteStore.fetchAll();
    await vi.advanceTimersByTimeAsync(0);
    expect(calls()).toEqual({ state: 2, profile: 1, sync: 1, metrics: 1, biometrics: 1, plan: 1, workouts: 1 });

    // 3 min: state again plus metrics/biometrics (2 min windows).
    await vi.advanceTimersByTimeAsync(90_000);
    await athleteStore.fetchAll();
    await vi.advanceTimersByTimeAsync(0);
    expect(calls()).toEqual({ state: 3, profile: 1, sync: 1, metrics: 2, biometrics: 2, plan: 1, workouts: 1 });

    // 5+ min: everything.
    await vi.advanceTimersByTimeAsync(150_000);
    await athleteStore.fetchAll();
    await vi.advanceTimersByTimeAsync(0);
    expect(calls()).toEqual({ state: 4, profile: 2, sync: 2, metrics: 3, biometrics: 3, plan: 2, workouts: 2 });
  });

  it('a forced fetch always reads every endpoint', async () => {
    await athleteStore.fetchAll();
    await vi.advanceTimersByTimeAsync(0);
    await athleteStore.fetchAll(true);
    await vi.advanceTimersByTimeAsync(0);
    expect(calls()).toEqual({ state: 2, profile: 2, sync: 2, metrics: 2, biometrics: 2, plan: 2, workouts: 2 });
  });

  it('a refresh without state keeps the shown readiness as tier 2 fallback', async () => {
    await athleteStore.fetchAll();
    await vi.advanceTimersByTimeAsync(0);
    expect(athleteStore.readiness).toBe(70);
    // Biometrics with no readiness on the current row; state is fresh enough after only metrics expire? Force the case:
    await vi.advanceTimersByTimeAsync(130_000); // state, metrics, biometrics due
    apiMock.getAthleteState.mockResolvedValue(null); // state fails
    apiMock.getBiometricsPage.mockResolvedValue({ series: [{ date: '2000-01-01' }], page: {} });
    await athleteStore.fetchAll();
    await vi.advanceTimersByTimeAsync(0);
    expect(athleteStore.readiness).toBe(70);
  });

  it('dueEndpoints lists stale endpoints; reset makes everything due', async () => {
    expect(athleteStore.dueEndpoints()).toHaveLength(7);
    await athleteStore.fetchAll();
    await vi.advanceTimersByTimeAsync(0);
    expect(athleteStore.dueEndpoints()).toEqual([]);
    athleteStore.reset();
    expect(athleteStore.dueEndpoints()).toHaveLength(7);
  });
});

describe('identity preservation', () => {
  it('keeps workouts/biometrics/metrics identity when a refresh returns the same data', async () => {
    const workouts = [
      { id: 'w2', started_at: '2026-06-02T10:00:00Z', tss: 50 },
      { id: 'w1', started_at: '2026-06-01T10:00:00Z', tss: 40 }
    ];
    resolveAllTier1();
    resolveAllTier2({
      getCompletedWorkouts: structuredClone(workouts),
      getBiometricsPage: { series: [{ date: '2026-06-01', hrv_rmssd: 50 }], page: {} },
      getAthleteMetrics: { trainingLoadData: [{ date: '2026-06-01', ctl: 1 }] }
    });
    await athleteStore.fetchAll();
    await vi.waitFor(() => expect(athleteStore.workouts).toHaveLength(2));
    const w = athleteStore.workouts;
    const b = athleteStore.biometrics;
    const m = athleteStore.metrics;
    const byDay = athleteStore.workoutsByLocalDay;

    // Same payloads, new objects.
    apiMock.getCompletedWorkouts.mockResolvedValue(structuredClone(workouts));
    apiMock.getBiometricsPage.mockResolvedValue({ series: [{ date: '2026-06-01', hrv_rmssd: 50 }], page: {} });
    apiMock.getAthleteMetrics.mockResolvedValue({ trainingLoadData: [{ date: '2026-06-01', ctl: 1 }] });
    await athleteStore.fetchAll(true);
    await new Promise((r) => setTimeout(r, 0));
    expect(apiMock.getCompletedWorkouts).toHaveBeenCalledTimes(2);
    expect(athleteStore.workouts).toBe(w);
    expect(athleteStore.biometrics).toBe(b);
    expect(athleteStore.metrics).toBe(m);
    expect(athleteStore.workoutsByLocalDay).toBe(byDay);

    // An edit to one row (same id/start) is a change.
    apiMock.getCompletedWorkouts.mockResolvedValue([{ ...workouts[0], rpe: 8 }, workouts[1]]);
    await athleteStore.fetchAll(true);
    await new Promise((r) => setTimeout(r, 0));
    expect(athleteStore.workouts).not.toBe(w);
    expect(athleteStore.workouts[0].rpe).toBe(8);
  });
});

describe('day maps', () => {
  it('groups workouts by local day and biometrics by date', () => {
    athleteStore.workouts = [
      { id: 'a', started_at: '2026-06-02T12:00:00Z' },
      { id: 'b', started_at: '2026-06-02T13:00:00Z' },
      { id: 'c', started_at: '2026-06-01T12:00:00Z' }
    ];
    athleteStore.biometrics = { series: [{ date: '2026-06-01', strain_score: 9 }] };
    for (const w of athleteStore.workouts) {
      const d = localDay(w.started_at);
      expect(athleteStore.workoutsByLocalDay.get(d)).toEqual(athleteStore.workouts.filter((x: any) => localDay(x.started_at) === d));
    }
    expect(athleteStore.biometricsByDate.get('2026-06-01')?.strain_score).toBe(9);
    athleteStore.workouts = [];
    expect(athleteStore.workoutsByLocalDay.size).toBe(0);
  });
});

describe('idle-scheduled cache writes', () => {
  beforeEach(() => {
    vi.useFakeTimers();
    resolveAllTier1();
    resolveAllTier2();
  });
  afterEach(() => {
    vi.useRealTimers();
  });

  it('coalesces writes and runs them off the hot path', async () => {
    const setItem = vi.spyOn(Storage.prototype, 'setItem');
    await athleteStore.fetchAll();
    await vi.advanceTimersByTimeAsync(0);
    await settle();
    await athleteStore.refreshProfile();
    await athleteStore.refreshProfile();
    const cacheWrites = () => setItem.mock.calls.filter(([k]) => k === CACHE_KEY).length;
    expect(cacheWrites()).toBe(0); // nothing written synchronously
    await vi.advanceTimersByTimeAsync(3000);
    expect(cacheWrites()).toBe(1); // three requested writes (refresh + 2 profile reloads), one write
    expect(JSON.parse(localStorage.getItem(CACHE_KEY)!).athleteId).toBe('ath-1');
  });

  it('flushes when the page is hidden', async () => {
    await athleteStore.fetchAll();
    await vi.advanceTimersByTimeAsync(0);
    expect(localStorage.getItem(CACHE_KEY)).toBeNull();
    window.dispatchEvent(new Event('pagehide'));
    expect(localStorage.getItem(CACHE_KEY)).not.toBeNull();
  });

  it('a pending write is dropped on reset (sign-out) and never lands for another user', async () => {
    await athleteStore.fetchAll();
    await vi.advanceTimersByTimeAsync(0);
    athleteStore.reset();
    await vi.advanceTimersByTimeAsync(3000);
    expect(localStorage.getItem(CACHE_KEY)).toBeNull();
    athleteStore.flushPersist();
    expect(localStorage.getItem(CACHE_KEY)).toBeNull();
  });
});

async function settle() {
  for (let i = 0; i < 10; i++) await vi.advanceTimersByTimeAsync(0);
}

describe('review fixes', () => {
  beforeEach(() => {
    vi.useFakeTimers();
    resolveAllTier1();
  });
  afterEach(() => {
    vi.useRealTimers();
  });

  it('a state-only refresh keeps readiness/HRV/sleep from the biometrics row', async () => {
    const today = localDay(new Date().toISOString());
    resolveAllTier2({
      getBiometricsPage: {
        series: [{ date: today, readiness_score: 82, recovery_score: 82, hrv_rmssd: 61, sleep_duration_min: 450 }],
        page: {}
      }
    });
    await athleteStore.fetchAll();
    await settle();
    expect([athleteStore.readiness, athleteStore.hrv, athleteStore.sleep]).toEqual([82, 61, 7.5]);
    await vi.advanceTimersByTimeAsync(90_000); // only state is due
    apiMock.getAthleteState.mockResolvedValue({ readiness_score: 70, hrv_rmssd: 40, sleep_hours: 7.433 });
    await athleteStore.fetchAll();
    await settle();
    expect(apiMock.getBiometricsPage).toHaveBeenCalledTimes(1);
    expect([athleteStore.readiness, athleteStore.hrv, athleteStore.sleep]).toEqual([82, 61, 7.5]);
  });

  it('a failed endpoint is retried after 60 s, not its full window', async () => {
    resolveAllTier2();
    apiMock.getCompletedWorkouts.mockResolvedValue(null); // offline
    await athleteStore.fetchAll();
    await settle();
    await vi.advanceTimersByTimeAsync(61_000);
    expect(athleteStore.dueEndpoints()).toEqual(['state', 'workouts']);
    apiMock.getCompletedWorkouts.mockResolvedValue([{ id: 'w1', started_at: '2026-06-01T10:00:00Z' }]);
    await athleteStore.fetchAll();
    await settle();
    expect(athleteStore.workouts).toHaveLength(1);
  });

  it('records when the last full load finished', async () => {
    resolveAllTier2();
    expect(athleteStore.dataChangedAt).toBe(0);
    await athleteStore.fetchAll();
    expect(athleteStore.dataChangedAt).toBe(Date.now());
  });

  it('writes the cache immediately after a user deletes a workout', async () => {
    athleteStore.workouts = [{ id: 'w1' }];
    apiMock.deleteWorkout.mockResolvedValue({ status: 'success' });
    await athleteStore.deleteWorkout('w1');
    expect(JSON.parse(localStorage.getItem(CACHE_KEY)!).workouts).toEqual([]);
  });
});

describe('skipping unchanged cache writes', () => {
  beforeEach(() => {
    vi.useFakeTimers();
    resolveAllTier1();
    resolveAllTier2({ getCompletedWorkouts: [{ id: 'w1', started_at: '2026-06-01T10:00:00Z' }] });
  });
  afterEach(() => {
    vi.useRealTimers();
  });

  it('a refresh that changed nothing does not rewrite the cache; a change does', async () => {
    const setItem = vi.spyOn(Storage.prototype, 'setItem');
    const writes = () => setItem.mock.calls.filter(([k]) => k === CACHE_KEY).length;
    await athleteStore.fetchAll();
    await settle();
    await vi.advanceTimersByTimeAsync(3000);
    expect(writes()).toBe(1);

    await athleteStore.fetchAll(true); // same data
    await settle();
    await vi.advanceTimersByTimeAsync(3000);
    expect(writes()).toBe(1);

    apiMock.getCompletedWorkouts.mockResolvedValue([{ id: 'w2', started_at: '2026-06-02T10:00:00Z' }]);
    await athleteStore.fetchAll(true);
    await settle();
    await vi.advanceTimersByTimeAsync(3000);
    expect(writes()).toBe(2);
    expect(JSON.parse(localStorage.getItem(CACHE_KEY)!).workouts[0].id).toBe('w2');
  });
});

describe('writes outside fetchAll invalidate the cached windows (PR #126 review)', () => {
  beforeEach(() => {
    vi.useFakeTimers();
    resolveAllTier1();
    resolveAllTier2({ getCompletedWorkouts: [{ id: 'w1', started_at: '2026-06-01T10:00:00Z' }] });
  });
  afterEach(() => {
    vi.useRealTimers();
  });

  async function loaded() {
    await athleteStore.fetchAll();
    await settle();
    Object.values(apiMock).forEach((fn) => fn.mockClear());
  }

  it('deleteWorkout refetches load/strain now and marks the data changed', async () => {
    await loaded();
    const before = athleteStore.dataChangedAt;
    await vi.advanceTimersByTimeAsync(10);
    apiMock.deleteWorkout.mockResolvedValue({ status: 'success' });
    await athleteStore.deleteWorkout('w1');
    await settle();
    expect(athleteStore.dataChangedAt).toBeGreaterThan(before);
    expect(apiMock.getAthleteState).toHaveBeenCalledTimes(1);
    expect(apiMock.getAthleteMetrics).toHaveBeenCalledTimes(1);
    expect(apiMock.getBiometricsPage).toHaveBeenCalledTimes(1);
    expect(apiMock.getCompletedWorkouts).not.toHaveBeenCalled();
  });

  it('connecting a provider refetches workouts/biometrics/metrics now and persists sync status', async () => {
    await loaded();
    athleteStore.applySyncStatus({ integrations: { garmin: { connected: true } } }, { connected: true });
    await settle();
    expect(athleteStore.syncStatus.integrations.garmin.connected).toBe(true);
    expect(apiMock.getCompletedWorkouts).toHaveBeenCalledTimes(1);
    expect(apiMock.getBiometricsPage).toHaveBeenCalledTimes(1);
    expect(apiMock.getAthleteMetrics).toHaveBeenCalledTimes(1);
    expect(apiMock.getSyncStatus).not.toHaveBeenCalled(); // just applied
    await vi.advanceTimersByTimeAsync(3000);
    expect(JSON.parse(localStorage.getItem(CACHE_KEY)!).syncStatus.integrations.garmin.connected).toBe(true);
  });

  it('a plain status read (no connect) does not refetch data', async () => {
    await loaded();
    athleteStore.applySyncStatus({ integrations: {} });
    await settle();
    expect(apiMock.getCompletedWorkouts).not.toHaveBeenCalled();
  });

  it('invalidate (coach writes) refetches only the named endpoints', async () => {
    await loaded();
    athleteStore.invalidate(['profile']);
    await settle();
    expect(apiMock.getAthleteProfile).toHaveBeenCalledTimes(1);
    expect(apiMock.getCompletedWorkouts).not.toHaveBeenCalled();
    expect(apiMock.getAthleteState).not.toHaveBeenCalled();
  });

  it('a background refresh that brings new biometrics marks the data changed', async () => {
    await loaded();
    const before = athleteStore.dataChangedAt;
    await vi.advanceTimersByTimeAsync(130_000);
    apiMock.getBiometricsPage.mockResolvedValue({ series: [{ date: '2026-06-01', hrv_rmssd: 70 }], page: {} });
    await athleteStore.fetchAll();
    await settle();
    expect(athleteStore.dataChangedAt).toBeGreaterThan(before);
  });

  it('an unchanged background refresh does not', async () => {
    await loaded();
    const before = athleteStore.dataChangedAt;
    await vi.advanceTimersByTimeAsync(400_000);
    await athleteStore.fetchAll();
    await settle();
    expect(athleteStore.dataChangedAt).toBe(before);
  });

  it('readiness keeps the biometrics row when state refreshes and biometrics fails', async () => {
    const today = localDay(new Date().toISOString());
    apiMock.getBiometricsPage.mockResolvedValue({
      series: [{ date: today, readiness_score: 82, recovery_score: 82, hrv_rmssd: 61, sleep_duration_min: 450 }],
      page: {}
    });
    await loaded();
    expect(athleteStore.readiness).toBe(82);
    await vi.advanceTimersByTimeAsync(130_000); // state + biometrics due
    apiMock.getAthleteState.mockResolvedValue({ readiness_score: 70, hrv_rmssd: 40, sleep_hours: 7 });
    apiMock.getBiometricsPage.mockResolvedValue(null);
    await athleteStore.fetchAll();
    await settle();
    expect(apiMock.getBiometricsPage).toHaveBeenCalledTimes(1);
    expect([athleteStore.readiness, athleteStore.hrv, athleteStore.sleep]).toEqual([82, 61, 7.5]);
  });

  it('free accounts never stamp or wait on the premium-only plan endpoint', async () => {
    authStoreMock.premium = false;
    await loaded();
    expect(athleteStore.dueEndpoints()).toEqual([]);
    authStoreMock.premium = true; // trial started
    expect(athleteStore.dueEndpoints()).toEqual(['plan']);
  });

  it('re-reads the time zone when the app comes back to the foreground', () => {
    const spy = vi.spyOn(Date.prototype, 'getTimezoneOffset').mockReturnValue(athleteStore.tzOffset + 60);
    const expected = athleteStore.tzOffset + 60;
    Object.defineProperty(document, 'visibilityState', { configurable: true, get: () => 'visible' });
    document.dispatchEvent(new Event('visibilitychange'));
    expect(athleteStore.tzOffset).toBe(expected);
    spy.mockRestore();
    athleteStore.syncTzOffset();
  });
});


describe('links that need reconnecting', () => {
  it("doesn't keep a Garmin link that needs reconnecting as connected", () => {
    athleteStore.applySyncStatus({
      integrations: { garmin: { connected: true, needs_reconnect: true, auth_method: 'credential' } }
    });
    expect(athleteStore.syncStatus.integrations.garmin.connected).toBe(false);
    expect(athleteStore.syncStatus.integrations.garmin.needs_reconnect).toBe(true);
  });
});

// AST-33: metrics and state loaded but the biometrics request failed, with no series cached.
// Today then said "No data" and Body "Last night hasn't synced yet" beside an AI summary
// quoting last night's numbers. The store must say the series didn't load.
describe('biometrics load failure', () => {
  it('flags a failed biometrics load with no series, and clears it once a series arrives', async () => {
    resolveAllTier1();
    resolveAllTier2({ getAthleteMetrics: { trainingLoadData: [{ date: '2027-01-01', tsb: 21.9 }] } });
    apiMock.getBiometricsPage.mockResolvedValue(null); // the request failed
    await athleteStore.fetchAll();
    await vi.waitFor(() => expect(athleteStore.metrics).not.toBeNull());
    expect(athleteStore.biometrics).toBeNull();
    expect(athleteStore.biometricsLoadFailed).toBe(true);

    apiMock.getBiometricsPage.mockResolvedValue({
      series: [{ date: '2027-01-01', recovery_score: 76, hrv_rmssd: 77 }],
      page: {}
    });
    await athleteStore.fetchAll(true);
    await vi.waitFor(() => expect(athleteStore.biometrics?.series).toHaveLength(1));
    expect(athleteStore.biometricsLoadFailed).toBe(false);
  });

  it('does not flag a failed refresh while an earlier series is still shown', async () => {
    resolveAllTier1();
    resolveAllTier2({ getBiometricsPage: { series: [{ date: '2026-12-31', recovery_score: 82 }], page: {} } });
    await athleteStore.fetchAll();
    await vi.waitFor(() => expect(athleteStore.biometrics?.series).toHaveLength(1));
    apiMock.getBiometricsPage.mockResolvedValue(null);
    await athleteStore.fetchAll(true);
    await vi.waitFor(() => expect(apiMock.getBiometricsPage).toHaveBeenCalledTimes(2));
    await Promise.resolve();
    expect(athleteStore.biometricsLoadFailed).toBe(false);
  });

  it('keeps the first series even when the timezone sync writes the profile while it loads', async () => {
    // The profile's offset differs from the device's, so fetchAll PATCHes it after tier 1.
    resolveAllTier1({ getAthleteProfile: { id: 'ath-1', timezone_offset_min: CURRENT_TZ_OFFSET_MIN + 60 } });
    resolveAllTier2();
    let release!: (v: unknown) => void;
    apiMock.getBiometricsPage.mockReturnValue(new Promise((r) => (release = r)));
    await athleteStore.fetchAll();
    await vi.waitFor(() => expect(apiMock.patchAthleteProfile).toHaveBeenCalled());
    release({ series: [{ date: '2027-01-01', recovery_score: 76 }], page: {} });
    await vi.waitFor(() => expect(athleteStore.biometrics?.series).toHaveLength(1));
  });

  it('reset clears the flag', async () => {
    resolveAllTier1();
    resolveAllTier2();
    apiMock.getBiometricsPage.mockResolvedValue(null);
    await athleteStore.fetchAll();
    await vi.waitFor(() => expect(athleteStore.biometricsLoadFailed).toBe(true));
    athleteStore.reset();
    expect(athleteStore.biometricsLoadFailed).toBe(false);
  });
});
