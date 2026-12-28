import 'fake-indexeddb/auto';
import { IDBFactory } from 'fake-indexeddb';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

vi.mock('$app/environment', () => ({ browser: true }));
vi.mock('../services/activityService', () => ({ getActivityDetail: vi.fn() }));
vi.mock('$lib/clientLog', () => ({ reportError: vi.fn() }));

import {
  __setWorkoutDetailBackend,
  clearAllWorkoutDetailCache,
  createIndexedDbBackend,
  loadCachedWorkoutDetail,
  saveWorkoutDetailToCache,
  txDone,
  type WorkoutDetailEntry
} from './workoutDetailCache';
import { setCacheOwner } from './cacheOwner';

const entry = (tag = 0): WorkoutDetailEntry => ({
  savedAt: Date.now(),
  streams: null,
  laps: [{ lap_index: tag } as never],
  intervals: null,
  zones: null
});
const meta = (id: string) => ({ id, savedAt: Date.now(), lastAccess: Date.now() });

/** A fake-indexeddb factory that also records every connection it opens. */
function recordingFactory(base = new IDBFactory()) {
  const dbs: IDBDatabase[] = [];
  const factory = {
    open: (name: string, version?: number) => {
      const req = base.open(name, version);
      req.addEventListener('success', () => dbs.push(req.result));
      return req;
    },
    deleteDatabase: vi.fn((name: string) => base.deleteDatabase(name)),
    cmp: base.cmp.bind(base),
    databases: base.databases.bind(base)
  } as unknown as IDBFactory & { deleteDatabase: ReturnType<typeof vi.fn> };
  return { factory, dbs, base };
}

afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
});

describe('createIndexedDbBackend', () => {
  it('stores, lists, reads and removes records per owner', async () => {
    const b = createIndexedDbBackend(new IDBFactory());
    await b.put('a', 'w1', entry(1), meta('w1'));
    await b.put('a', 'w2', entry(2), meta('w2'));
    await b.put('b', 'w1', entry(3), meta('w1'));
    expect((await b.listMeta('a')).map((m) => m.id).sort()).toEqual(['w1', 'w2']);
    expect((await b.listMeta('b')).map((m) => m.id)).toEqual(['w1']);
    expect((await b.get('b', 'w1'))?.laps).toEqual([{ lap_index: 3 }]);
    await b.remove('a', ['w1']);
    expect(await b.get('a', 'w1')).toBeUndefined();
    expect((await b.listMeta('a')).map((m) => m.id)).toEqual(['w2']);
    await b.clearAll();
    expect(await b.listMeta('a')).toEqual([]);
    expect(await b.listMeta('b')).toEqual([]);
  });

  it('touch refreshes an existing meta row but never creates an orphan', async () => {
    const b = createIndexedDbBackend(new IDBFactory());
    await b.touch('a', meta('ghost'));
    expect(await b.listMeta('a')).toEqual([]);
    await b.put('a', 'w1', entry(), { id: 'w1', savedAt: 1, lastAccess: 1 });
    await b.touch('a', { id: 'w1', savedAt: 1, lastAccess: 99 });
    expect((await b.listMeta('a'))[0].lastAccess).toBe(99);
  });

  it('reopens after WebKit closes the connection (onclose) instead of failing', async () => {
    const { factory, dbs } = recordingFactory();
    const b = createIndexedDbBackend(factory);
    await b.put('a', 'w1', entry(1), meta('w1'));
    // What WKWebView does on backgrounding: the connection is closed under us.
    dbs[0].close();
    dbs[0].onclose?.(new Event('close'));
    expect((await b.get('a', 'w1'))?.laps).toEqual([{ lap_index: 1 }]);
    expect(dbs.length).toBe(2);
  });

  it('reopens after a versionchange from another tab', async () => {
    const { factory, dbs } = recordingFactory();
    const b = createIndexedDbBackend(factory);
    await b.put('a', 'w1', entry(1), meta('w1'));
    dbs[0].onversionchange?.(new Event('versionchange') as IDBVersionChangeEvent);
    expect(await b.get('a', 'w1')).toBeDefined();
    expect(dbs.length).toBe(2);
  });

  it('wipe deletes the database when clearing fails', async () => {
    const { factory, dbs, base } = recordingFactory();
    const b = createIndexedDbBackend(factory);
    await b.put('a', 'w1', entry(), meta('w1'));
    dbs[0].transaction = () => {
      throw new DOMException('closed', 'InvalidStateError');
    };
    await b.wipe!();
    expect(factory.deleteDatabase).toHaveBeenCalled();
    expect(await createIndexedDbBackend(base).listMeta('a')).toEqual([]);
  });
});

describe('createIndexedDbBackend open lifecycle', () => {
  /** An open request the test fires by hand. */
  function manualFactory() {
    const reqs: Array<Record<string, unknown> & { result: unknown }> = [];
    const factory = {
      open: () => {
        const req = { result: undefined as unknown } as Record<string, unknown> & { result: unknown };
        reqs.push(req);
        return req;
      },
      deleteDatabase: vi.fn()
    } as unknown as IDBFactory;
    return { factory, reqs };
  }
  const fakeDb = () => ({ close: vi.fn(), objectStoreNames: { contains: () => true } });

  it('times out a hung open, and closes the connection if it opens later', async () => {
    vi.useFakeTimers();
    const { factory, reqs } = manualFactory();
    const b = createIndexedDbBackend(factory, 1000);
    const p = b.listMeta('a');
    const rejected = expect(p).rejects.toMatchObject({ name: 'TimeoutError' });
    await vi.advanceTimersByTimeAsync(1000);
    await rejected;
    const d = fakeDb();
    reqs[0].result = d;
    (reqs[0].onsuccess as () => void)();
    expect(d.close).toHaveBeenCalled();
  });

  it('closes a connection that succeeds after the open was blocked', async () => {
    vi.useFakeTimers();
    const { factory, reqs } = manualFactory();
    const b = createIndexedDbBackend(factory, 1000);
    const p = b.listMeta('a');
    (reqs[0].onblocked as () => void)();
    await expect(p).rejects.toMatchObject({ name: 'AbortError' });
    // The blocked open's timer was cancelled.
    expect(vi.getTimerCount()).toBe(0);
    const d = fakeDb();
    reqs[0].result = d;
    (reqs[0].onsuccess as () => void)();
    expect(d.close).toHaveBeenCalled();
  });

  it('cancels the open timer on success', async () => {
    vi.useFakeTimers();
    const { factory, reqs } = manualFactory();
    const b = createIndexedDbBackend(factory, 1000);
    void b.listMeta('a').catch(() => {});
    const d = fakeDb();
    reqs[0].result = d;
    (reqs[0].onsuccess as () => void)();
    expect(vi.getTimerCount()).toBe(0);
    expect(d.close).not.toHaveBeenCalled();
  });
});

describe('txDone', () => {
  it("rejects with the failing request's error (tx.error is still null then)", async () => {
    const tx = { error: null } as unknown as IDBTransaction;
    const p = txDone(tx);
    const handlers = tx as unknown as Record<'onerror' | 'onabort', (ev?: unknown) => void>;
    const quota = new DOMException('full', 'QuotaExceededError');
    handlers.onerror({ target: { error: quota } });
    handlers.onabort();
    await expect(p).rejects.toBe(quota);
  });
});

describe('sign-out wipe through the module', () => {
  let base: IDBFactory;
  beforeEach(() => {
    localStorage.clear();
    setCacheOwner('user-a');
    base = new IDBFactory();
  });

  it('wipes IndexedDB on sign-out even after the session degraded to memory', async () => {
    const backend = createIndexedDbBackend(base);
    __setWorkoutDetailBackend(backend);
    await saveWorkoutDetailToCache('w1', entry());
    await saveWorkoutDetailToCache('w2', entry());
    // Degrade: a read fails (e.g. connection lost) → memory-only for the session.
    vi.spyOn(backend, 'get').mockRejectedValueOnce(new Error('connection lost'));
    __setWorkoutDetailBackend(backend); // relaunch-like: w1 no longer in memory
    await loadCachedWorkoutDetail('w1');
    await clearAllWorkoutDetailCache();
    expect(await createIndexedDbBackend(base).listMeta('user-a')).toEqual([]);
  });
});
