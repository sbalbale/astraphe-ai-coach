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

describe('premium 403', () => {
  it('drops everything held and bumps version when any request is refused for premium', async () => {
    serve([w('a', '2026-05-02')]);
    await store.ensureRange('2026-05-01', '2026-05-07');
    const v = store.version;
    clock += STALE_MS;
    getWorkoutsMock.mockRejectedValueOnce(new ApiError('Premium membership required.', 403));
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {});
    await store.ensureRange('2026-05-01', '2026-05-07'); // stale: background refresh gets the 403
    await vi.waitFor(() => expect(store.version).toBe(v + 1));
    expect(store.covers('2026-05-01', '2026-05-07')).toBe(false);
    expect(store.slice('2026-05-01', '2026-05-07')).toEqual([]);
    warn.mockRestore();
  });
});

describe('invalidate', () => {
  it('marks held days stale and bumps version; the next ensureRange refreshes them', async () => {
    serve([w('a', '2026-05-02')]);
    await store.ensureRange('2026-05-01', '2026-05-07');
    const v = store.version;
    const refresh = deferred<Workout[]>();
    getWorkoutsMock.mockReturnValueOnce(refresh.promise);
    store.invalidate();
    expect(store.version).toBe(v + 1);
    // Stale-while-revalidate: the held copy now, the refreshed one shortly after.
    expect((await store.ensureRange('2026-05-01', '2026-05-07'))[0].date).toBe('2026-05-02');
    refresh.resolve([w('a', '2026-05-05')]);
    await vi.waitFor(() => expect(store.slice('2026-05-01', '2026-05-07')[0].date).toBe('2026-05-05'));
    expect(getWorkoutsMock).toHaveBeenCalledTimes(2);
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
