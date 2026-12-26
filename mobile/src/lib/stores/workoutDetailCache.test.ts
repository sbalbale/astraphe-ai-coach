import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

// SvelteKit's $app/environment reports `browser: false` under vitest (it's not an
// actual browser build target), but every function in this module short-circuits
// to a no-op when !browser -- force it true so the real cache logic runs.
vi.mock('$app/environment', () => ({ browser: true }));

const getActivityDetailMock = vi.fn();
vi.mock('../services/activityService', () => ({
  getActivityDetail: (...args: unknown[]) => getActivityDetailMock(...args)
}));
vi.mock('$lib/clientLog', () => ({ reportError: vi.fn() }));

import {
  __setWorkoutDetailBackend,
  clearAllWorkoutDetailCache,
  clearWorkoutDetailFromCache,
  createMemoryBackend,
  getCachedWorkoutDetail,
  hasCachedWorkoutDetail,
  loadCachedWorkoutDetail,
  MAX_ENTRIES,
  preloadWorkoutDetail,
  saveWorkoutDetailToCache,
  type WorkoutDetailBackend
} from './workoutDetailCache';
import { setCacheOwner } from './cacheOwner';

function sampleData(tag = 0) {
  return { streams: null, laps: [{ lap_index: tag } as never], intervals: null, zones: null };
}

let store: ReturnType<typeof createMemoryBackend>;

/** Fresh module state over the same stored records, as after an app relaunch. */
function relaunch() {
  __setWorkoutDetailBackend(store);
}

beforeEach(() => {
  localStorage.clear();
  setCacheOwner('user-a');
  getActivityDetailMock.mockReset();
  store = createMemoryBackend();
  __setWorkoutDetailBackend(store);
});

afterEach(() => {
  vi.restoreAllMocks();
  vi.useRealTimers();
});

describe('legacy localStorage migration', () => {
  it('deletes the old single-key blobs on first use', async () => {
    localStorage.setItem('astraphe:workout-detail:v3:user-a', '{"w1":{}}');
    localStorage.setItem('astraphe:workout-detail:v2', '{}');
    localStorage.setItem('astraphe:other', 'keep');
    await loadCachedWorkoutDetail('w1');
    expect(localStorage.getItem('astraphe:workout-detail:v3:user-a')).toBeNull();
    expect(localStorage.getItem('astraphe:workout-detail:v2')).toBeNull();
    expect(localStorage.getItem('astraphe:other')).toBe('keep');
  });

  it('never writes workout detail to localStorage', async () => {
    await saveWorkoutDetailToCache('w1', sampleData());
    expect(Object.keys(localStorage).filter((k) => k.startsWith('astraphe:workout-detail:'))).toEqual([]);
  });
});

describe('per-user keying', () => {
  it('keeps each user in their own cache', async () => {
    await saveWorkoutDetailToCache('w1', sampleData());
    setCacheOwner('user-b');
    expect(await loadCachedWorkoutDetail('w1')).toBeNull();
    await saveWorkoutDetailToCache('w2', sampleData());
    setCacheOwner('user-a');
    expect(await loadCachedWorkoutDetail('w1')).not.toBeNull();
    expect(await loadCachedWorkoutDetail('w2')).toBeNull();
  });

  it('caches nothing while the user is unknown', async () => {
    setCacheOwner(null);
    await saveWorkoutDetailToCache('w1', sampleData());
    expect(await loadCachedWorkoutDetail('w1')).toBeNull();
    expect(store.size()).toBe(0);
  });

  it('clearAll removes every user', async () => {
    await saveWorkoutDetailToCache('w1', sampleData());
    setCacheOwner('user-b');
    await saveWorkoutDetailToCache('w2', sampleData());
    await clearAllWorkoutDetailCache();
    expect(store.size()).toBe(0);
    expect(await loadCachedWorkoutDetail('w2')).toBeNull();
  });

  it('drops a preload that finishes after the account changed', async () => {
    let resolve!: (v: unknown) => void;
    getActivityDetailMock.mockReturnValue(new Promise((r) => (resolve = r)));
    const p = preloadWorkoutDetail('w9');
    await Promise.resolve();
    await Promise.resolve();
    setCacheOwner('user-b');
    resolve({ streams: null, laps: [], intervals: null, zones: null });
    await p;
    expect(await loadCachedWorkoutDetail('w9')).toBeNull();
    setCacheOwner('user-a');
    expect(await loadCachedWorkoutDetail('w9')).toBeNull();
    expect(store.size()).toBe(0);
  });
});

describe('memory front cache', () => {
  it('serves a just-saved entry synchronously', () => {
    void saveWorkoutDetailToCache('w1', sampleData(7));
    expect(getCachedWorkoutDetail('w1')?.laps).toEqual([{ lap_index: 7 }]);
  });

  it('reads a stored record once, then serves it from memory', async () => {
    await saveWorkoutDetailToCache('w1', sampleData(3));
    relaunch();
    const get = vi.spyOn(store, 'get');
    expect(getCachedWorkoutDetail('w1')).toBeNull(); // not decoded yet
    expect((await loadCachedWorkoutDetail('w1'))?.laps).toEqual([{ lap_index: 3 }]);
    expect(getCachedWorkoutDetail('w1')).not.toBeNull();
    await loadCachedWorkoutDetail('w1');
    expect(get).toHaveBeenCalledTimes(1);
  });

  it('a newer save wins over a slower stored read', async () => {
    await saveWorkoutDetailToCache('w1', sampleData(1));
    relaunch();
    const pending = loadCachedWorkoutDetail('w1');
    void saveWorkoutDetailToCache('w1', sampleData(2));
    expect((await pending)?.laps).toEqual([{ lap_index: 2 }]);
  });
});

describe('races', () => {
  it('a clear during a stored read does not resurrect the stale entry', async () => {
    await saveWorkoutDetailToCache('w1', sampleData());
    relaunch();
    const pending = loadCachedWorkoutDetail('w1');
    await Promise.resolve();
    await Promise.resolve();
    void clearWorkoutDetailFromCache('w1');
    expect(await pending).toBeNull();
    expect(getCachedWorkoutDetail('w1')).toBeNull();
  });

  it('a save in flight when the cache is cleared is not persisted', async () => {
    let releaseRemove!: () => void;
    const realRemove = store.remove.bind(store);
    for (let i = 0; i < MAX_ENTRIES; i++) await saveWorkoutDetailToCache(`w${i}`, sampleData());
    vi.spyOn(store, 'remove').mockImplementationOnce(
      (o, ids) => new Promise<void>((r) => (releaseRemove = () => void realRemove(o, ids).then(r)))
    );
    const saving = saveWorkoutDetailToCache('late', sampleData()); // evicts → blocks in remove
    await new Promise((r) => setTimeout(r, 0));
    await clearAllWorkoutDetailCache();
    releaseRemove();
    await saving;
    expect(store.size()).toBe(0);
  });

  it('after a backend failure, records only it held are no longer advertised', async () => {
    await saveWorkoutDetailToCache('w1', sampleData());
    relaunch();
    vi.spyOn(store, 'get').mockRejectedValueOnce(new Error('connection lost'));
    await preloadWorkoutDetail('w1'); // loads the index; already cached, so no fetch
    expect(hasCachedWorkoutDetail('w1')).toBe(true);
    expect(await loadCachedWorkoutDetail('w1')).toBeNull();
    expect(hasCachedWorkoutDetail('w1')).toBe(false);
  });
});

describe('review regressions', () => {
  /** Fill storage to the cap so the next new save evicts, and block that eviction. */
  async function saveBlockedInEviction(id: string, tag: number) {
    for (let i = 0; i < MAX_ENTRIES; i++) await saveWorkoutDetailToCache(`f${i}`, sampleData());
    let release!: () => void;
    const realRemove = store.remove.bind(store);
    vi.spyOn(store, 'remove').mockImplementationOnce(
      (o, ids) => new Promise<void>((r) => (release = () => void realRemove(o, ids).then(r)))
    );
    const saving = saveWorkoutDetailToCache(id, sampleData(tag));
    await new Promise((r) => setTimeout(r, 0));
    return { saving, release: () => release() };
  }

  it('a save superseded by clearWorkoutDetailFromCache is not written back', async () => {
    const { saving, release } = await saveBlockedInEviction('w1', 1);
    await clearWorkoutDetailFromCache('w1');
    release();
    await saving;
    relaunch();
    expect(await loadCachedWorkoutDetail('w1')).toBeNull();
  });

  it('an older save does not overwrite a newer one for the same id', async () => {
    const { saving, release } = await saveBlockedInEviction('w1', 1);
    await saveWorkoutDetailToCache('w1', sampleData(2));
    release();
    await saving;
    relaunch();
    expect((await loadCachedWorkoutDetail('w1'))?.laps).toEqual([{ lap_index: 2 }]);
  });

  it('a save whose quota retry fails stays memory-only and is not advertised or touched', async () => {
    await saveWorkoutDetailToCache('w0', sampleData());
    vi.spyOn(store, 'put').mockRejectedValue(new DOMException('full', 'QuotaExceededError'));
    const touch = vi.spyOn(store, 'touch');
    await saveWorkoutDetailToCache('w1', sampleData(1));
    expect(getCachedWorkoutDetail('w1')?.laps).toEqual([{ lap_index: 1 }]); // memory still serves it
    expect(touch).not.toHaveBeenCalled();
    // Pushed out of memory: no longer claimed as cached.
    vi.mocked(store.put).mockRestore();
    for (let i = 0; i < 10; i++) await saveWorkoutDetailToCache(`x${i}`, sampleData());
    expect(hasCachedWorkoutDetail('w1')).toBe(false);
  });

  it('an orphan meta row (no detail) is removed from storage when found', async () => {
    await saveWorkoutDetailToCache('w1', sampleData());
    relaunch();
    vi.spyOn(store, 'get').mockResolvedValueOnce(undefined);
    const remove = vi.spyOn(store, 'remove');
    expect(await loadCachedWorkoutDetail('w1')).toBeNull();
    expect(remove).toHaveBeenCalledWith('user-a', ['w1']);
  });

  it('a clear before the index loads keeps the id out of the loaded index', async () => {
    await saveWorkoutDetailToCache('w1', sampleData());
    let releaseList!: () => void;
    const realList = store.listMeta.bind(store);
    vi.spyOn(store, 'listMeta').mockImplementationOnce(
      (o) => new Promise((r) => (releaseList = () => void realList(o).then(r)))
    );
    relaunch();
    const clearing = clearWorkoutDetailFromCache('w1');
    releaseList();
    await clearing;
    expect(hasCachedWorkoutDetail('w1')).toBe(false);
    // A save right after a clear still counts.
    await saveWorkoutDetailToCache('w1', sampleData());
    expect(hasCachedWorkoutDetail('w1')).toBe(true);
  });

  it('a preload waiting on the index does not fetch after sign-out', async () => {
    let releaseList!: () => void;
    vi.spyOn(store, 'listMeta').mockImplementationOnce(
      () => new Promise((r) => (releaseList = () => r([])))
    );
    relaunch();
    const p = preloadWorkoutDetail('w1');
    setCacheOwner('user-b');
    releaseList();
    await p;
    expect(getActivityDetailMock).not.toHaveBeenCalled();
  });
});

describe('expiry', () => {
  it('drops expired records when the index loads', async () => {
    vi.useFakeTimers({ toFake: ['Date'] });
    vi.setSystemTime(new Date('2026-01-01T00:00:00Z'));
    await saveWorkoutDetailToCache('w1', sampleData());
    vi.setSystemTime(new Date('2026-01-09T00:00:00Z'));
    relaunch();
    expect(await loadCachedWorkoutDetail('w1')).toBeNull();
    expect(store.size()).toBe(0);
  });

  it('drops an expired in-memory entry', async () => {
    vi.useFakeTimers({ toFake: ['Date'] });
    vi.setSystemTime(new Date('2026-01-01T00:00:00Z'));
    await saveWorkoutDetailToCache('w1', sampleData());
    vi.setSystemTime(new Date('2026-01-09T00:00:00Z'));
    expect(getCachedWorkoutDetail('w1')).toBeNull();
    expect(hasCachedWorkoutDetail('w1')).toBe(false);
  });
});

describe('LRU eviction', () => {
  it(`keeps at most ${MAX_ENTRIES} records, evicting the least recently used`, async () => {
    vi.useFakeTimers({ toFake: ['Date'] });
    let t = Date.parse('2026-01-01T00:00:00Z');
    for (let i = 0; i < MAX_ENTRIES; i++) {
      vi.setSystemTime(t++);
      await saveWorkoutDetailToCache(`w${i}`, sampleData(i));
    }
    // Touch w0 so w1 becomes the least recently used.
    relaunch();
    vi.setSystemTime(t++);
    await loadCachedWorkoutDetail('w0');
    vi.setSystemTime(t++);
    await saveWorkoutDetailToCache('new', sampleData());
    expect(store.size()).toBe(MAX_ENTRIES);
    relaunch();
    expect(await loadCachedWorkoutDetail('w1')).toBeNull();
    expect(await loadCachedWorkoutDetail('w0')).not.toBeNull();
    expect(await loadCachedWorkoutDetail('new')).not.toBeNull();
  });

  it('re-saving an id overwrites rather than adding a record', async () => {
    await saveWorkoutDetailToCache('w1', sampleData(1));
    await saveWorkoutDetailToCache('w1', sampleData(2));
    expect(store.size()).toBe(1);
    relaunch();
    expect((await loadCachedWorkoutDetail('w1'))?.laps).toEqual([{ lap_index: 2 }]);
  });

  it('on a quota error drops the older half and retries', async () => {
    for (let i = 0; i < 4; i++) await saveWorkoutDetailToCache(`w${i}`, sampleData(i));
    const realPut = store.put.bind(store);
    vi.spyOn(store, 'put')
      .mockImplementationOnce(() => Promise.reject(new DOMException('full', 'QuotaExceededError')))
      .mockImplementation(realPut);
    await saveWorkoutDetailToCache('w4', sampleData(4));
    relaunch();
    expect(await loadCachedWorkoutDetail('w4')).not.toBeNull();
    expect(store.size()).toBeLessThan(5);
  });
});

describe('storage failures', () => {
  function failingBackend(): WorkoutDetailBackend {
    const fail = () => Promise.reject(new Error('IndexedDB broke'));
    return { listMeta: fail, get: fail, put: fail, touch: fail, remove: fail, clearAll: fail };
  }

  it('falls back to memory when the backend throws', async () => {
    __setWorkoutDetailBackend(failingBackend());
    await expect(saveWorkoutDetailToCache('w1', sampleData(5))).resolves.toBeUndefined();
    expect((await loadCachedWorkoutDetail('w1'))?.laps).toEqual([{ lap_index: 5 }]);
    await expect(clearAllWorkoutDetailCache()).resolves.toBeUndefined();
  });

  it('works memory-only without IndexedDB (jsdom default)', async () => {
    __setWorkoutDetailBackend(null);
    expect(typeof indexedDB).toBe('undefined');
    await saveWorkoutDetailToCache('w1', sampleData());
    expect(await loadCachedWorkoutDetail('w1')).not.toBeNull();
    // Memory-only entries evicted from memory stop being advertised.
    for (let i = 0; i < 12; i++) await saveWorkoutDetailToCache(`x${i}`, sampleData());
    expect(hasCachedWorkoutDetail('w1')).toBe(false);
  });
});

describe('clearWorkoutDetailFromCache', () => {
  it('removes a specific entry', async () => {
    await saveWorkoutDetailToCache('w1', sampleData());
    await saveWorkoutDetailToCache('w2', sampleData());
    await clearWorkoutDetailFromCache('w1');
    relaunch();
    expect(await loadCachedWorkoutDetail('w1')).toBeNull();
    expect(await loadCachedWorkoutDetail('w2')).not.toBeNull();
  });

  it('is a no-op when the entry does not exist', async () => {
    await expect(clearWorkoutDetailFromCache('missing')).resolves.toBeUndefined();
  });
});

describe('preloadWorkoutDetail', () => {
  it('no-ops for an empty workoutId', async () => {
    await preloadWorkoutDetail('');
    expect(getActivityDetailMock).not.toHaveBeenCalled();
  });

  it('fetches and caches when not already cached', async () => {
    getActivityDetailMock.mockResolvedValue({
      streams: null,
      laps: [{ lap_index: 1 }],
      intervals: null,
      zones: null
    });
    await preloadWorkoutDetail('w1');
    expect(getActivityDetailMock).toHaveBeenCalledWith('w1');
    expect(getCachedWorkoutDetail('w1')?.laps).toEqual([{ lap_index: 1 }]);
  });

  it('defaults laps to [] when the response omits them', async () => {
    getActivityDetailMock.mockResolvedValue({ streams: null, laps: undefined, intervals: null, zones: null });
    await preloadWorkoutDetail('w2');
    expect(getCachedWorkoutDetail('w2')?.laps).toEqual([]);
  });

  it('skips fetching, and reads no record, when already cached', async () => {
    await saveWorkoutDetailToCache('w1', sampleData());
    relaunch();
    const get = vi.spyOn(store, 'get');
    await preloadWorkoutDetail('w1'); // index load only
    await preloadWorkoutDetail('w1'); // index hit
    expect(getActivityDetailMock).not.toHaveBeenCalled();
    expect(get).not.toHaveBeenCalled();
  });

  it('swallows a fetch failure', async () => {
    getActivityDetailMock.mockRejectedValue(new Error('network down'));
    await expect(preloadWorkoutDetail('w3')).resolves.toBeUndefined();
  });

  it('deduplicates concurrent preloads for the same workoutId', async () => {
    let resolveFn: (v: unknown) => void;
    getActivityDetailMock.mockReturnValue(
      new Promise((resolve) => {
        resolveFn = resolve;
      })
    );
    const p1 = preloadWorkoutDetail('w4');
    const p2 = preloadWorkoutDetail('w4');
    await Promise.resolve();
    await Promise.resolve();
    resolveFn!({ streams: null, laps: [], intervals: null, zones: null });
    await Promise.all([p1, p2]);
    expect(getActivityDetailMock).toHaveBeenCalledTimes(1);
  });
});
