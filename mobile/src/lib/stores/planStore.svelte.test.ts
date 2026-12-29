import { beforeEach, describe, expect, it, vi } from 'vitest';

const getWorkoutsMock = vi.fn();
vi.mock('../api', () => ({
  api: { getWorkoutsOrThrow: (...args: unknown[]) => getWorkoutsMock(...args) }
}));

import { PlanStore, STALE_MS, contiguousRuns, daysInRange } from './planStore.svelte';
import { notifyPlanChanged } from '../planEvents';
import { ApiError } from '../apiError';
import type { Workout } from '$lib/types/training';

function w(id: string, date: string, extra: Partial<Workout> = {}): Workout {
  return {
    id,
    date,
    title: id,
    sport: 'run',
    primary_zone: 'Endurance',
    duration_minutes: 45,
    projected_tss: 50,
    description: '',
    structure: [],
    completed: false,
    ...extra
  };
}

/** Serves rows from a fake server plan, honouring the requested range. */
function serve(rows: Workout[]) {
  getWorkoutsMock.mockImplementation(async (start: string, end: string) =>
    rows.filter((r) => r.date >= start && r.date <= end)
  );
}

function deferred<T>() {
  let resolve!: (v: T) => void;
  let reject!: (e: unknown) => void;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

let store: PlanStore;
let clock = 1_000_000;

beforeEach(() => {
  getWorkoutsMock.mockReset();
  store = new PlanStore();
  clock = 1_000_000;
  store.now = () => clock;
});

describe('range math', () => {
  it('lists every day of a range, either order, across month and DST boundaries', () => {
    expect(daysInRange('2026-03-28', '2026-04-02')).toEqual([
      '2026-03-28',
      '2026-03-29',
      '2026-03-30',
      '2026-03-31',
      '2026-04-01',
      '2026-04-02'
    ]);
    expect(daysInRange('2026-01-02', '2026-01-01')).toEqual(['2026-01-01', '2026-01-02']);
    expect(daysInRange('bad', '2026-01-01')).toEqual([]);
  });

  it('groups days into contiguous runs, joining short gaps only when allowed', () => {
    const days = ['2026-05-01', '2026-05-02', '2026-05-05', '2026-05-20'];
    expect(contiguousRuns(days)).toEqual([
      ['2026-05-01', '2026-05-02'],
      ['2026-05-05', '2026-05-05'],
      ['2026-05-20', '2026-05-20']
    ]);
    expect(contiguousRuns(days, 7)).toEqual([
      ['2026-05-01', '2026-05-05'],
      ['2026-05-20', '2026-05-20']
    ]);
    expect(contiguousRuns(days, 7, (d) => d !== '2026-05-04')).toEqual([
      ['2026-05-01', '2026-05-02'],
      ['2026-05-05', '2026-05-05'],
      ['2026-05-20', '2026-05-20']
    ]);
  });
});

describe('ensureRange', () => {
  it('fetches a range once, then serves it from the cache', async () => {
    serve([w('a', '2026-05-02'), w('b', '2026-05-04')]);
    expect((await store.ensureRange('2026-05-01', '2026-05-07')).map((x) => x.id)).toEqual(['a', 'b']);
    expect((await store.ensureRange('2026-05-03', '2026-05-05')).map((x) => x.id)).toEqual(['b']);
    expect(getWorkoutsMock).toHaveBeenCalledTimes(1);
    expect(store.covers('2026-05-01', '2026-05-07')).toBe(true);
    expect(store.covers('2026-05-01', '2026-05-08')).toBe(false);
  });

  it('requests only the days not held', async () => {
    serve([]);
    await store.ensureRange('2026-05-10', '2026-05-18'); // longer than MERGE_GAP_DAYS
    await store.ensureRange('2026-05-01', '2026-05-31');
    expect(getWorkoutsMock.mock.calls).toEqual([
      ['2026-05-10', '2026-05-18'],
      ['2026-05-01', '2026-05-09'],
      ['2026-05-19', '2026-05-31']
    ]);
  });

  it('bridges a short held gap with one request instead of two', async () => {
    serve([]);
    await store.ensureRange('2026-05-10', '2026-05-10');
    await store.ensureRange('2026-05-01', '2026-05-31');
    expect(getWorkoutsMock.mock.calls).toEqual([
      ['2026-05-10', '2026-05-10'],
      ['2026-05-01', '2026-05-31']
    ]);
  });

  it('dedupes in-flight requests: an overlapping call waits for the running one', async () => {
    const first = deferred<Workout[]>();
    getWorkoutsMock.mockReturnValueOnce(first.promise);
    getWorkoutsMock.mockResolvedValueOnce([w('late', '2026-05-20')]);
    const a = store.ensureRange('2026-05-01', '2026-05-14');
    const b = store.ensureRange('2026-05-01', '2026-05-14');
    const c = store.ensureRange('2026-05-10', '2026-05-20');
    expect(getWorkoutsMock.mock.calls).toEqual([
      ['2026-05-01', '2026-05-14'],
      ['2026-05-15', '2026-05-20']
    ]);
    first.resolve([w('x', '2026-05-12')]);
    expect((await a).map((x) => x.id)).toEqual(['x']);
    expect((await b).map((x) => x.id)).toEqual(['x']);
    expect((await c).map((x) => x.id)).toEqual(['x', 'late']);
  });

  it('serves stale days at once and refreshes them in the background', async () => {
    serve([w('a', '2026-05-02', { title: 'old' })]);
    await store.ensureRange('2026-05-01', '2026-05-07');
    clock += STALE_MS + 1;

    const refresh = deferred<Workout[]>();
    getWorkoutsMock.mockReturnValueOnce(refresh.promise);
    const rows = await store.ensureRange('2026-05-01', '2026-05-07');
    expect(rows[0].title).toBe('old'); // resolved before the refresh answered
    expect(getWorkoutsMock).toHaveBeenCalledTimes(2);

    refresh.resolve([w('a', '2026-05-02', { title: 'new' })]);
    await vi.waitFor(() => expect(store.slice('2026-05-01', '2026-05-07')[0].title).toBe('new'));
    // Fresh again: no request.
    await store.ensureRange('2026-05-01', '2026-05-07');
    expect(getWorkoutsMock).toHaveBeenCalledTimes(2);
  });

  it('keeps the stale copy when a background refresh fails', async () => {
    serve([w('a', '2026-05-02')]);
    await store.ensureRange('2026-05-01', '2026-05-07');
    clock += STALE_MS;
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {});
    getWorkoutsMock.mockRejectedValueOnce(new ApiError('offline', 0));
    expect((await store.ensureRange('2026-05-01', '2026-05-07')).map((x) => x.id)).toEqual(['a']);
    await vi.waitFor(() => expect(warn).toHaveBeenCalled());
    expect(store.slice('2026-05-01', '2026-05-07').map((x) => x.id)).toEqual(['a']);
    warn.mockRestore();
  });

  it('rejects when a needed request fails, and caches nothing for it', async () => {
    getWorkoutsMock.mockRejectedValueOnce(new ApiError('Premium membership required.', 403));
    await expect(store.ensureRange('2026-05-01', '2026-05-07')).rejects.toMatchObject({ status: 403 });
    expect(store.covers('2026-05-01', '2026-05-07')).toBe(false);
    serve([]);
    await store.ensureRange('2026-05-01', '2026-05-07');
    expect(getWorkoutsMock).toHaveBeenCalledTimes(2);
  });

  it('force refetches the whole range and waits for it', async () => {
    serve([w('a', '2026-05-02')]);
    await store.ensureRange('2026-05-01', '2026-05-07');
    serve([w('b', '2026-05-03')]);
    expect((await store.ensureRange('2026-05-01', '2026-05-07', { force: true })).map((x) => x.id)).toEqual(['b']);
    expect(getWorkoutsMock).toHaveBeenLastCalledWith('2026-05-01', '2026-05-07');
  });

  it('drops out-of-range and duplicate rows, sorts a day hardest first', async () => {
    getWorkoutsMock.mockResolvedValueOnce([
      w('easy', '2026-05-02', { projected_tss: 20 }),
      w('hard', '2026-05-02', { projected_tss: 90 }),
      w('hard', '2026-05-02', { projected_tss: 90 }),
      w('outside', '2026-06-01')
    ]);
    const rows = await store.ensureRange('2026-05-01', '2026-05-07');
    expect(rows.map((x) => x.id)).toEqual(['hard', 'easy']);
  });

  it('moves a session off its old held day when a newer range shows it elsewhere', async () => {
    serve([w('m', '2026-05-02')]);
    await store.ensureRange('2026-05-01', '2026-05-03');
    serve([w('m', '2026-05-20')]);
    await store.ensureRange('2026-05-20', '2026-05-20');
    expect(store.slice('2026-05-01', '2026-05-31').map((x) => [x.id, x.date])).toEqual([['m', '2026-05-20']]);
  });
});

describe('findSession (WorkoutPlanPanel intervals)', () => {
  it('asks the server when the held day lacks the session (Major: stale snapshot cached no intervals)', async () => {
    serve([]); // day held as a rest day
    await store.ensureRange('2026-05-02', '2026-05-02');
    // The session was added since (by the coach / another device): the cache doesn't have it.
    serve([w('s', '2026-05-02', { structure: [{ duration_minutes: 10 } as never] })]);
    const found = await store.findSession('2026-05-02', 's');
    expect(found?.structure).toHaveLength(1);
    expect(getWorkoutsMock).toHaveBeenCalledTimes(2);
  });

  it('answers from the cache when the held day has the session', async () => {
    serve([w('s', '2026-05-02')]);
    await store.ensureRange('2026-05-02', '2026-05-02');
    expect((await store.findSession('2026-05-02', 's'))?.id).toBe('s');
    expect(getWorkoutsMock).toHaveBeenCalledTimes(1);
  });

  it('force always asks the server', async () => {
    serve([w('s', '2026-05-02', { title: 'old' })]);
    await store.ensureRange('2026-05-02', '2026-05-02');
    serve([w('s', '2026-05-02', { title: 'new' })]);
    expect((await store.findSession('2026-05-02', 's', { force: true }))?.title).toBe('new');
  });
});

describe('premium 403', () => {
  it('drops everything held and bumps version when any request is refused for premium', async () => {
    serve([w('a', '2026-05-02')]);
    await store.ensureRange('2026-05-01', '2026-05-07');
    const v = store.version;
    clock += STALE_MS;
    getWorkoutsMock.mockReset();
    getWorkoutsMock.mockRejectedValue(new ApiError('Premium membership required.', 403));
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {});
    const changes: unknown[] = [];
    store.subscribe((c) => changes.push(c));
    // Stale: the background refresh gets the 403 (and a retry, if the drop lands first, too).
    await store.ensureRange('2026-05-01', '2026-05-07').catch(() => {});
    await vi.waitFor(() => expect(store.version).toBeGreaterThan(v));
    expect(store.covers('2026-05-01', '2026-05-07')).toBe(false);
    expect(store.slice('2026-05-01', '2026-05-07')).toEqual([]);
    expect(changes).toContainEqual({ premiumRequired: true });
    warn.mockRestore();
  });
});

describe('invalidate', () => {
  it('bumps version; the next ensureRange waits for fresh data while slice keeps the old copy', async () => {
    serve([w('a', '2026-05-02')]);
    await store.ensureRange('2026-05-01', '2026-05-07');
    const v = store.version;
    const refresh = deferred<Workout[]>();
    getWorkoutsMock.mockReturnValueOnce(refresh.promise);
    store.invalidate();
    expect(store.version).toBe(v + 1);
    const p = store.ensureRange('2026-05-01', '2026-05-07');
    let settled = false;
    void p.then(() => (settled = true));
    await Promise.resolve();
    await Promise.resolve();
    expect(settled).toBe(false); // a known write: not served from the cache
    expect(store.slice('2026-05-01', '2026-05-07')[0].date).toBe('2026-05-02'); // no empty flash
    refresh.resolve([w('a', '2026-05-05')]);
    expect((await p)[0].date).toBe('2026-05-05');
    expect(getWorkoutsMock).toHaveBeenCalledTimes(2);
  });

  it('surfaces a failed refresh after a write to the caller (no silent stale copy)', async () => {
    serve([]);
    await store.ensureRange('2026-05-01', '2026-05-07');
    store.invalidate();
    getWorkoutsMock.mockRejectedValueOnce(new ApiError('Too many requests.', 429));
    await expect(store.ensureRange('2026-05-01', '2026-05-07')).rejects.toMatchObject({ status: 429 });
  });

  it('drops a pre-write response even when nothing else refetches (Major: stale write after invalidate)', async () => {
    const before = deferred<Workout[]>();
    getWorkoutsMock.mockReturnValueOnce(before.promise);
    const loading = store.ensureRange('2026-05-01', '2026-05-07');
    store.invalidate();
    getWorkoutsMock.mockResolvedValueOnce([w('after', '2026-05-03')]);
    before.resolve([w('before', '2026-05-03')]);
    // The waiting caller asks again rather than resolving with the pre-write rows.
    expect((await loading).map((x) => x.id)).toEqual(['after']);
    expect(store.slice('2026-05-01', '2026-05-07').map((x) => x.id)).toEqual(['after']);
    expect(getWorkoutsMock).toHaveBeenCalledTimes(2);
  });

  it('an older request never overwrites a newer one in the same epoch (forced reload vs background refresh)', async () => {
    serve([w('a', '2026-05-02', { title: 'v0' })]);
    await store.ensureRange('2026-05-01', '2026-05-07');
    clock += STALE_MS;
    const bg = deferred<Workout[]>();
    getWorkoutsMock.mockReturnValueOnce(bg.promise);
    await store.ensureRange('2026-05-01', '2026-05-07'); // starts the background refresh
    getWorkoutsMock.mockResolvedValueOnce([w('a', '2026-05-02', { title: 'forced' })]);
    await store.ensureRange('2026-05-01', '2026-05-07', { force: true });
    bg.resolve([w('a', '2026-05-02', { title: 'old-bg' })]);
    await bg.promise;
    await Promise.resolve();
    expect(store.slice('2026-05-01', '2026-05-07')[0].title).toBe('forced');
  });

  it('does not hold a caller on a background refresh of a day it can already show', async () => {
    serve([w('a', '2026-05-02')]);
    await store.ensureRange('2026-05-01', '2026-05-07');
    clock += STALE_MS;
    const bg = deferred<Workout[]>();
    getWorkoutsMock.mockReturnValueOnce(bg.promise);
    await store.ensureRange('2026-05-01', '2026-05-07');
    // Second screen while the refresh is still out (and about to fail offline).
    expect((await store.ensureRange('2026-05-02', '2026-05-02')).map((x) => x.id)).toEqual(['a']);
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {});
    bg.reject(new ApiError('offline', 0));
    await vi.waitFor(() => expect(warn).toHaveBeenCalled());
    warn.mockRestore();
  });

  it('does not reuse a request that started before the write', async () => {
    const before = deferred<Workout[]>();
    getWorkoutsMock.mockReturnValueOnce(before.promise);
    void store.ensureRange('2026-05-01', '2026-05-07');
    store.invalidate();
    getWorkoutsMock.mockResolvedValueOnce([w('after', '2026-05-03')]);
    const rows = await store.ensureRange('2026-05-01', '2026-05-07');
    expect(rows.map((x) => x.id)).toEqual(['after']);
    // The pre-write answer lands late: it must not overwrite the newer one.
    before.resolve([w('before', '2026-05-03')]);
    await before.promise;
    await Promise.resolve();
    expect(store.slice('2026-05-01', '2026-05-07').map((x) => x.id)).toEqual(['after']);
  });

  it('runs on every plan write signalled by the api (planEvents)', async () => {
    // The module singleton listens; a fresh PlanStore instance does not.
    const { planStore } = await import('./planStore.svelte');
    const v = planStore.version;
    notifyPlanChanged();
    expect(planStore.version).toBe(v + 1);
  });
});

describe('reset', () => {
  it('forgets every day and drops responses for the previous user', async () => {
    const pending = deferred<Workout[]>();
    serve([w('a', '2026-05-02')]);
    await store.ensureRange('2026-05-01', '2026-05-07');
    getWorkoutsMock.mockReturnValueOnce(pending.promise);
    void store.ensureRange('2026-05-08', '2026-05-09');
    store.reset();
    expect(store.slice('2026-05-01', '2026-05-07')).toEqual([]);
    pending.resolve([w('other-user', '2026-05-08')]);
    await pending.promise;
    await Promise.resolve();
    expect(store.slice('2026-05-01', '2026-05-31')).toEqual([]);
  });

  it('notifies subscribers on each write', async () => {
    serve([]);
    const fn = vi.fn();
    const off = store.subscribe(fn);
    await store.ensureRange('2026-05-01', '2026-05-01');
    expect(fn).toHaveBeenCalledTimes(1);
    off();
    await store.ensureRange('2026-05-02', '2026-05-02');
    expect(fn).toHaveBeenCalledTimes(1);
  });
});
