import { browser } from '$app/environment';
import {
  getActivityDetail,
  type ActivityDetail,
  type ActivityIntervals,
  type ActivityLap,
  type ActivityStreams,
  type ActivityZones,
} from '../services/activityService';

import { getCacheOwner, removeStorageKeysWithPrefix } from './cacheOwner';
import { reportError } from '$lib/clientLog';

/**
 * Cached workout detail (full 1-s streams, laps, intervals, zones), one record per
 * workout per user.
 *
 * Records live in IndexedDB, not localStorage: a 2-h ride's streams are 0.5–1 MB, so
 * twenty of them in one localStorage blob overran WKWebView's ~5 MB quota and starved
 * the other caches that share it. In front of the store sits an in-memory Map of
 * recently used entries, and a small per-user index (id → savedAt / lastAccess) that
 * answers "is this cached?" without reading any record.
 *
 * Without IndexedDB (private mode, jsdom, or an open that throws) the cache is
 * in-memory only. Nothing is cached while the user is unknown.
 */

/** The old single-blob localStorage keys (`…:v2`, `…:v3:<uid>`), deleted on first use. */
const LEGACY_PREFIX = 'astraphe:workout-detail:';

const CACHE_TTL_MS = 7 * 24 * 60 * 60 * 1000; // 7 days
/** Most records kept per user in storage, least recently used evicted first. */
export const MAX_ENTRIES = 20;
/** Most entries kept decoded in memory (each can be ~1 MB of arrays). */
const MAX_MEMORY_ENTRIES = 8;

export interface WorkoutDetailEntry {
  savedAt: number;
  streams: ActivityStreams | null;
  laps: ActivityLap[];
  intervals: ActivityIntervals | null;
  zones: ActivityZones | null;
}

export type WorkoutDetailData = Pick<ActivityDetail, 'streams' | 'laps' | 'intervals' | 'zones'>;

export interface WorkoutDetailMeta {
  id: string;
  savedAt: number;
  lastAccess: number;
}

/** Where records are kept. Every method may reject; callers degrade to memory. */
export interface WorkoutDetailBackend {
  listMeta(owner: string): Promise<WorkoutDetailMeta[]>;
  get(owner: string, id: string): Promise<WorkoutDetailEntry | undefined>;
  put(owner: string, id: string, entry: WorkoutDetailEntry, meta: WorkoutDetailMeta): Promise<void>;
  touch(owner: string, meta: WorkoutDetailMeta): Promise<void>;
  remove(owner: string, ids: string[]): Promise<void>;
  clearAll(): Promise<void>;
  /** Sign-out wipe that must not fail quietly: clearAll, else delete the whole database. */
  wipe?(): Promise<void>;
  /** True when nothing outlives memory (no IndexedDB). */
  readonly ephemeral?: boolean;
}

// ---------------------------------------------------------------------------
// Backends

/** Keeps nothing: the in-memory front cache is then the whole cache. */
export function createNullBackend(): WorkoutDetailBackend {
  return {
    ephemeral: true,
    listMeta: async () => [],
    get: async () => undefined,
    put: async () => {},
    touch: async () => {},
    remove: async () => {},
    clearAll: async () => {},
  };
}

/** A Map-backed store with the same semantics as IndexedDB (for tests and benchmarks). */
export function createMemoryBackend(): WorkoutDetailBackend & { size(): number } {
  const records = new Map<string, { entry: WorkoutDetailEntry; meta: WorkoutDetailMeta }>();
  const k = (owner: string, id: string) => JSON.stringify([owner, id]);
  return {
    size: () => records.size,
    async listMeta(owner) {
      const out: WorkoutDetailMeta[] = [];
      for (const [key, r] of records) if (JSON.parse(key)[0] === owner) out.push({ ...r.meta });
      return out;
    },
    async get(owner, id) {
      return records.get(k(owner, id))?.entry;
    },
    async put(owner, id, entry, meta) {
      records.set(k(owner, id), { entry, meta: { ...meta } });
    },
    async touch(owner, meta) {
      const r = records.get(k(owner, meta.id));
      if (r) r.meta = { ...meta };
    },
    async remove(owner, ids) {
      for (const id of ids) records.delete(k(owner, id));
    },
    async clearAll() {
      records.clear();
    },
  };
}

const DB_NAME = 'astraphe-workout-detail';
const DB_VERSION = 1;
/** [owner, id] → WorkoutDetailEntry (the big record). */
const DETAIL_STORE = 'detail';
/** [owner, id] → WorkoutDetailMeta (tiny; read whole to build the index). */
const META_STORE = 'meta';

function promisify<T>(req: IDBRequest<T>): Promise<T> {
  return new Promise((resolve, reject) => {
    req.onsuccess = () => resolve(req.result);
    req.onerror = () => reject(req.error);
  });
}

export function txDone(tx: IDBTransaction): Promise<void> {
  return new Promise((resolve, reject) => {
    // A failing request (e.g. QuotaExceededError) reports here before the transaction
    // aborts; tx.error is only set by then, so keep the request's own error.
    let requestError: DOMException | null = null;
    tx.onerror = (ev) => {
      requestError ??= (ev.target as IDBRequest | null)?.error ?? null;
    };
    tx.oncomplete = () => resolve();
    tx.onabort = () =>
      reject(requestError ?? tx.error ?? new DOMException('Transaction aborted', 'AbortError'));
  });
}

/** Opening IndexedDB can hang in WKWebView after a process restart: give up after this. */
const OPEN_TIMEOUT_MS = 3000;

/** Every key [owner, *]: arrays sort after strings, so [owner, []] bounds them all. */
function ownerRange(owner: string): IDBKeyRange {
  return IDBKeyRange.bound([owner], [owner, []]);
}

export function createIndexedDbBackend(
  factory: IDBFactory,
  openTimeoutMs = OPEN_TIMEOUT_MS
): WorkoutDetailBackend {
  let dbPromise: Promise<IDBDatabase> | null = null;
  let openDb: IDBDatabase | null = null;
  function db(): Promise<IDBDatabase> {
    if (dbPromise) return dbPromise;
    const p: Promise<IDBDatabase> = new Promise<IDBDatabase>((resolve, reject) => {
      let settled = false;
      const fail = (e: unknown) => {
        if (settled) return;
        settled = true;
        clearTimeout(timer);
        reject(e);
      };
      const timer = setTimeout(
        () => fail(new DOMException('IndexedDB open timed out', 'TimeoutError')),
        openTimeoutMs
      );
      let req: IDBOpenDBRequest;
      try {
        req = factory.open(DB_NAME, DB_VERSION);
      } catch (e) {
        fail(e);
        return;
      }
      req.onupgradeneeded = () => {
        const d = req.result;
        if (!d.objectStoreNames.contains(DETAIL_STORE)) d.createObjectStore(DETAIL_STORE);
        if (!d.objectStoreNames.contains(META_STORE)) d.createObjectStore(META_STORE);
      };
      req.onsuccess = () => {
        const d = req.result;
        if (settled) {
          // We already gave up on this open (timeout / blocked): don't leak the connection.
          d.close();
          return;
        }
        settled = true;
        clearTimeout(timer);
        const drop = () => {
          if (dbPromise === p) dbPromise = null;
          if (openDb === d) openDb = null;
        };
        // Another tab upgrading the schema: let it, and reopen on next use.
        d.onversionchange = () => {
          d.close();
          drop();
        };
        // WebKit closes connections when the app backgrounds or its storage process
        // restarts: reopen on next use instead of failing every call.
        d.onclose = drop;
        openDb = d;
        resolve(d);
      };
      req.onerror = () => fail(req.error);
      req.onblocked = () => fail(new DOMException('IndexedDB open blocked', 'AbortError'));
    });
    dbPromise = p;
    p.catch(() => {
      if (dbPromise === p) dbPromise = null;
    });
    return p;
  }

  async function clearAll(): Promise<void> {
    const d = await db();
    const tx = d.transaction([DETAIL_STORE, META_STORE], 'readwrite');
    tx.objectStore(DETAIL_STORE).clear();
    tx.objectStore(META_STORE).clear();
    await txDone(tx);
  }

  function deleteDatabase(): Promise<void> {
    openDb?.close();
    openDb = null;
    dbPromise = null;
    return new Promise((resolve, reject) => {
      const timer = setTimeout(
        () => reject(new DOMException('IndexedDB delete timed out', 'TimeoutError')),
        openTimeoutMs
      );
      const req = factory.deleteDatabase(DB_NAME);
      req.onsuccess = () => {
        clearTimeout(timer);
        resolve();
      };
      req.onerror = () => {
        clearTimeout(timer);
        reject(req.error);
      };
      // Blocked by another tab's connection: the delete still runs once it closes.
    });
  }

  return {
    async listMeta(owner) {
      const d = await db();
      const tx = d.transaction(META_STORE, 'readonly');
      return (await promisify(tx.objectStore(META_STORE).getAll(ownerRange(owner)))) as WorkoutDetailMeta[];
    },
    async get(owner, id) {
      const d = await db();
      const tx = d.transaction(DETAIL_STORE, 'readonly');
      return (await promisify(tx.objectStore(DETAIL_STORE).get([owner, id]))) as WorkoutDetailEntry | undefined;
    },
    async put(owner, id, entry, meta) {
      const d = await db();
      const tx = d.transaction([DETAIL_STORE, META_STORE], 'readwrite');
      tx.objectStore(DETAIL_STORE).put(entry, [owner, id]);
      tx.objectStore(META_STORE).put(meta, [owner, id]);
      await txDone(tx);
    },
    async touch(owner, meta) {
      const d = await db();
      const tx = d.transaction(META_STORE, 'readwrite');
      const store = tx.objectStore(META_STORE);
      const key = [owner, meta.id];
      // Only refresh a record that exists: never create a meta row without its detail.
      const probe = store.getKey(key);
      probe.onsuccess = () => {
        if (probe.result !== undefined) store.put(meta, key);
      };
      await txDone(tx);
    },
    async remove(owner, ids) {
      if (!ids.length) return;
      const d = await db();
      const tx = d.transaction([DETAIL_STORE, META_STORE], 'readwrite');
      for (const id of ids) {
        tx.objectStore(DETAIL_STORE).delete([owner, id]);
        tx.objectStore(META_STORE).delete([owner, id]);
      }
      await txDone(tx);
    },
    clearAll,
    async wipe() {
      try {
        await clearAll();
      } catch {
        await deleteDatabase();
      }
    },
  };
}

function defaultBackend(): WorkoutDetailBackend {
  try {
    if (typeof indexedDB !== 'undefined' && indexedDB && typeof IDBKeyRange !== 'undefined') {
      return createIndexedDbBackend(indexedDB);
    }
  } catch {
    // Some private modes throw on merely touching indexedDB.
  }
  return createNullBackend();
}

// ---------------------------------------------------------------------------
// Cache state

let backend: WorkoutDetailBackend | null = null;
/** The persistent backend we degraded away from, still wiped on sign-out. */
let degradedFrom: WorkoutDetailBackend | null = null;
let legacyCleared = false;
/** Bumped by clearAll: writes started under an older generation are dropped. */
let generation = 0;

function getBackend(): WorkoutDetailBackend {
  if (!backend) backend = defaultBackend();
  if (!legacyCleared) {
    legacyCleared = true;
    // One-time migration: the old single-key blob only wastes localStorage quota now.
    removeStorageKeysWithPrefix([LEGACY_PREFIX]);
  }
  return backend;
}

/** IndexedDB failed at runtime: stop using it for this session, keep what's in memory. */
function degrade(e: unknown, where: string): void {
  reportError(e, `workoutCache.${where}`, 'warning');
  if (backend && !backend.ephemeral) degradedFrom = backend;
  backend = createNullBackend();
  // Only what's in memory survives: stop advertising records we can no longer read.
  if (state) for (const id of [...state.index.keys()]) if (!state.memory.has(id)) state.index.delete(id);
}

function isQuotaError(e: unknown): boolean {
  return (e as { name?: unknown } | null)?.name === 'QuotaExceededError';
}

interface OwnerState {
  owner: string;
  /** Every id known to be stored for this owner, with its LRU metadata. */
  index: Map<string, WorkoutDetailMeta>;
  /** Decoded entries, in LRU order (oldest first). */
  memory: Map<string, WorkoutDetailEntry>;
  /** Resolves once the index has been read from storage. */
  ready: Promise<void>;
  isReady: boolean;
  /** Ids cleared before the index loaded: the loaded index must not bring them back. */
  clearedWhileLoading: Set<string>;
  /** In-flight preloads, by workout id. */
  preloads: Set<string>;
}

let state: OwnerState | null = null;

function isFresh(savedAt: number, now = Date.now()): boolean {
  return now - savedAt < CACHE_TTL_MS;
}

/** The current user's cache state, or null while the user is unknown. */
function current(): OwnerState | null {
  if (!browser) return null;
  const owner = getCacheOwner();
  if (!owner) return null;
  if (state?.owner === owner) return state;
  const s: OwnerState = {
    owner,
    index: new Map(),
    memory: new Map(),
    ready: Promise.resolve(),
    isReady: false,
    clearedWhileLoading: new Set(),
    preloads: new Set(),
  };
  const b = getBackend();
  s.ready = b
    .listMeta(owner)
    .then(
      (metas) => {
        // Signed out, switched account, or degraded while loading: nothing to index.
        if (state !== s || backend !== b) return;
        const now = Date.now();
        const expired: string[] = [];
        for (const m of metas) {
          if (s.clearedWhileLoading.has(m.id)) continue;
          if (isFresh(m.savedAt, now)) {
            // Don't clobber an entry saved while the index was loading.
            if (!s.index.has(m.id)) s.index.set(m.id, m);
          } else expired.push(m.id);
        }
        if (expired.length) b.remove(owner, expired).catch((e) => degrade(e, 'expire'));
      },
      (e) => degrade(e, 'index')
    )
    .finally(() => {
      s.isReady = true;
      s.clearedWhileLoading.clear();
    });
  state = s;
  return s;
}

function rememberInMemory(s: OwnerState, id: string, entry: WorkoutDetailEntry): void {
  s.memory.delete(id);
  s.memory.set(id, entry);
  while (s.memory.size > MAX_MEMORY_ENTRIES) {
    const oldest = s.memory.keys().next().value as string;
    s.memory.delete(oldest);
    // Memory is the only copy: it's gone, so stop advertising it.
    if (backend?.ephemeral) s.index.delete(oldest);
  }
}

function forget(s: OwnerState, ids: string[]): void {
  for (const id of ids) {
    s.index.delete(id);
    s.memory.delete(id);
  }
}

function touch(s: OwnerState, id: string): void {
  const meta = s.index.get(id);
  if (!meta) return;
  meta.lastAccess = Date.now();
  if (state !== s) return;
  backend?.touch(s.owner, { ...meta }).catch((e) => degrade(e, 'touch'));
}

// ---------------------------------------------------------------------------
// Public API

/**
 * The cached detail if it is already decoded in memory (no storage read), else null.
 * Use this for the first paint; fall back to `loadCachedWorkoutDetail`.
 */
export function getCachedWorkoutDetail(workoutId: string): WorkoutDetailEntry | null {
  const s = current();
  if (!s) return null;
  const entry = s.memory.get(workoutId);
  if (!entry) return null;
  if (!isFresh(entry.savedAt)) {
    void clearWorkoutDetailFromCache(workoutId);
    return null;
  }
  rememberInMemory(s, workoutId, entry);
  touch(s, workoutId);
  return entry;
}

/** Whether a fresh entry is known to be stored (no record read). Before the index loads: memory only. */
export function hasCachedWorkoutDetail(workoutId: string): boolean {
  const s = current();
  if (!s) return false;
  const entry = s.memory.get(workoutId);
  if (entry) return isFresh(entry.savedAt);
  const meta = s.index.get(workoutId);
  return !!meta && isFresh(meta.savedAt);
}

/** The cached detail: memory first, then one storage record. */
export async function loadCachedWorkoutDetail(workoutId: string): Promise<WorkoutDetailEntry | null> {
  const hit = getCachedWorkoutDetail(workoutId);
  if (hit) return hit;
  const s = current();
  if (!s) return null;
  await s.ready;
  if (state !== s) return null; // account changed meanwhile
  // A save raced ahead of us.
  const raced = s.memory.get(workoutId);
  if (raced) return raced;
  const meta = s.index.get(workoutId);
  if (!meta) return null;
  if (!isFresh(meta.savedAt)) {
    await clearWorkoutDetailFromCache(workoutId);
    return null;
  }
  let entry: WorkoutDetailEntry | undefined;
  try {
    entry = await getBackend().get(s.owner, workoutId);
  } catch (e) {
    degrade(e, 'get');
    return null;
  }
  if (state !== s) return null;
  // A newer save may have landed while we read.
  const newer = s.memory.get(workoutId);
  if (newer) return newer;
  // Cleared (or replaced) while we read: what we got is stale.
  if (s.index.get(workoutId) !== meta) return null;
  if (!entry) {
    // A meta row with no detail (orphan): drop it from storage too, or it returns on relaunch.
    forget(s, [workoutId]);
    getBackend()
      .remove(s.owner, [workoutId])
      .catch((e) => degrade(e, 'remove'));
    return null;
  }
  rememberInMemory(s, workoutId, entry);
  touch(s, workoutId);
  return entry;
}

/**
 * Cache a workout's detail for the current user. Memory is updated synchronously;
 * the returned promise settles when the record is persisted (callers needn't await).
 */
export function saveWorkoutDetailToCache(workoutId: string, data: WorkoutDetailData): Promise<void> {
  const s = current();
  if (!s) return Promise.resolve();
  const now = Date.now();
  const entry: WorkoutDetailEntry = {
    streams: data.streams,
    laps: data.laps ?? [],
    intervals: data.intervals,
    zones: data.zones,
    savedAt: now,
  };
  const meta: WorkoutDetailMeta = { id: workoutId, savedAt: now, lastAccess: now };
  rememberInMemory(s, workoutId, entry);
  s.index.set(workoutId, meta);
  s.clearedWhileLoading.delete(workoutId);
  return persist(s, workoutId, entry, meta);
}

async function persist(
  s: OwnerState,
  id: string,
  entry: WorkoutDetailEntry,
  meta: WorkoutDetailMeta
): Promise<void> {
  const gen = generation;
  // Still the current account and cache generation, and this save is still the one the
  // index holds for `id` (not cleared, superseded by a newer save, or evicted).
  const live = () => state === s && gen === generation && s.index.get(id) === meta;
  await s.ready;
  if (!live()) return;
  const b = getBackend();
  // LRU: keep the newest MAX_ENTRIES (by last access), this one included.
  const evict = [...s.index.values()]
    .filter((m) => m.id !== id)
    .sort((a, b2) => a.lastAccess - b2.lastAccess)
    .slice(0, Math.max(0, s.index.size - MAX_ENTRIES))
    .map((m) => m.id);
  forget(s, evict);
  try {
    if (evict.length) await b.remove(s.owner, evict);
    if (!live()) return;
    await b.put(s.owner, id, entry, { ...meta });
  } catch (e) {
    if (!live()) return;
    if (isQuotaError(e)) {
      // Make room: drop the older half and retry once.
      const older = [...s.index.values()]
        .filter((m) => m.id !== id)
        .sort((a, b2) => a.lastAccess - b2.lastAccess);
      const drop = older.slice(0, Math.ceil(older.length / 2)).map((m) => m.id);
      if (drop.length) {
        forget(s, drop);
        try {
          await b.remove(s.owner, drop);
          if (!live()) return;
          await b.put(s.owner, id, entry, { ...meta });
          return;
        } catch {
          // fall through
        }
      }
      // Not persisted: keep it in memory only, and don't advertise (or touch) a record
      // storage doesn't hold.
      if (s.index.get(id) === meta) s.index.delete(id);
    } else {
      degrade(e, 'put');
    }
  }
}

export async function clearWorkoutDetailFromCache(workoutId: string): Promise<void> {
  const s = current();
  if (!s) return;
  forget(s, [workoutId]);
  if (!s.isReady) s.clearedWhileLoading.add(workoutId);
  await s.ready;
  if (state !== s) return;
  try {
    await getBackend().remove(s.owner, [workoutId]);
  } catch (e) {
    degrade(e, 'remove');
  }
}

/** Every user's cached workout detail, including the old localStorage caches. */
export async function clearAllWorkoutDetailCache(): Promise<void> {
  if (!browser) return;
  generation++;
  state = null;
  removeStorageKeysWithPrefix([LEGACY_PREFIX]);
  // Wipe what's on disk even if this session degraded to memory (connection lost, open
  // timed out): the signed-out user's streams must not stay on a shared device.
  const active = getBackend();
  const target = active.ephemeral ? degradedFrom : active;
  if (!target) return;
  try {
    await (target.wipe ? target.wipe() : target.clearAll());
    if (target === degradedFrom) {
      // Storage works again: the next user gets it back.
      backend = target;
      degradedFrom = null;
    }
  } catch (e) {
    if (target === active) degrade(e, 'clearAll');
    else reportError(e, 'workoutCache.clearAll', 'warning');
  }
}

/**
 * Fetch and cache a workout's detail ahead of the user opening it (row hover/touch).
 * Already-cached ids return without any storage read.
 */
export async function preloadWorkoutDetail(workoutId: string): Promise<void> {
  if (!browser || !workoutId) return;
  const s = current();
  if (!s) return;
  if (s.preloads.has(workoutId)) return;
  if (hasCachedWorkoutDetail(workoutId)) return;
  s.preloads.add(workoutId);
  try {
    if (!s.isReady) {
      await s.ready;
      // Signed out or switched account meanwhile: don't fetch under the new session.
      if (current() !== s) return;
      if (hasCachedWorkoutDetail(workoutId)) return;
    }
    const detail = await getActivityDetail(workoutId);
    // The account changed while this was loading: don't file it under the new user.
    if (current() !== s) return;
    void saveWorkoutDetailToCache(workoutId, {
      streams: detail.streams,
      laps: detail.laps ?? [],
      intervals: detail.intervals,
      zones: detail.zones,
    });
  } catch (e) {
    reportError(e, 'workoutCache.preload', 'warning');
  } finally {
    s.preloads.delete(workoutId);
  }
}

/** Test/benchmark hook: swap the storage backend and drop all in-memory state. */
export function __setWorkoutDetailBackend(b: WorkoutDetailBackend | null): void {
  backend = b;
  degradedFrom = null;
  generation++;
  state = null;
  legacyCleared = false;
}
