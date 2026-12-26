/**
 * Workout detail cache: old single localStorage blob vs per-record store + memory front.
 *
 *   NODE_OPTIONS=--no-experimental-webstorage pnpm vitest bench --run src/lib/stores/workoutDetailCache.bench.ts
 *
 * Synthetic cache: 20 workouts, each a 2-h ride with 1-s streams. No IndexedDB in
 * node, so "after" uses a backend that structuredClones on put/get (what IndexedDB
 * does), which is the per-record serialization cost.
 */
import { bench, describe, vi } from 'vitest';

vi.mock('$app/environment', () => ({ browser: true }));
vi.mock('../services/activityService', () => ({ getActivityDetail: vi.fn() }));
vi.mock('$lib/clientLog', () => ({ reportError: vi.fn() }));

import {
  __setWorkoutDetailBackend,
  getCachedWorkoutDetail,
  preloadWorkoutDetail,
  saveWorkoutDetailToCache,
  type WorkoutDetailBackend,
  type WorkoutDetailEntry,
  type WorkoutDetailMeta
} from './workoutDetailCache';
import { setCacheOwner } from './cacheOwner';

const N = 20;
const SECS = 2 * 60 * 60;

function ride(seed: number): WorkoutDetailEntry {
  const r = (i: number, m: number) => Math.round((Math.sin(i * 0.01 + seed) + 1) * m * 10) / 10;
  const ts = {
    time: Array.from({ length: SECS }, (_, i) => i),
    heartrate: Array.from({ length: SECS }, (_, i) => Math.round(120 + r(i, 20))),
    watts: Array.from({ length: SECS }, (_, i) => Math.round(150 + r(i, 80))),
    cadence: Array.from({ length: SECS }, (_, i) => Math.round(80 + r(i, 10))),
    velocity_smooth: Array.from({ length: SECS }, (_, i) => 8 + r(i, 2)),
    distance: Array.from({ length: SECS }, (_, i) => Math.round(i * 8.3 * 10) / 10),
    altitude: Array.from({ length: SECS }, (_, i) => 100 + r(i, 50)),
    grade_smooth: Array.from({ length: SECS }, (_, i) => r(i, 3) - 3),
    moving: Array.from({ length: SECS }, () => true),
    latlng: Array.from({ length: SECS }, (_, i) => [41.7 + i * 1e-5, -72.6 - i * 1e-5] as [number, number])
  };
  return { savedAt: Date.now(), streams: { time_series: ts, resolution_seconds: 1 }, laps: [], intervals: null, zones: null };
}

const entries = Array.from({ length: N }, (_, i) => ride(i));
const data = (i: number) => {
  const { savedAt: _s, ...rest } = entries[i];
  return rest;
};

// ---- before: the old single-key localStorage implementation, reproduced ----
const OLD_KEY = 'astraphe:workout-detail:v3:bench';
const oldBlob = JSON.stringify(Object.fromEntries(entries.map((e, i) => [`w${i}`, e])));
// jsdom's localStorage enforces a 5 MB quota (as WKWebView does); this blob is larger,
// so model storage as a plain string slot to measure the parse/stringify cost alone.
let oldStore = oldBlob;
console.log(`old blob: ${(oldBlob.length / 1e6).toFixed(1)} MB for ${N} rides`);
function oldLoad(): Record<string, WorkoutDetailEntry> {
  const parsed = JSON.parse(oldStore) as Record<string, WorkoutDetailEntry>;
  const now = Date.now();
  const clean: Record<string, WorkoutDetailEntry> = {};
  for (const [id, e] of Object.entries(parsed)) if (now - e.savedAt < 7 * 864e5) clean[id] = e;
  return clean;
}
function oldSave(id: string, d: ReturnType<typeof data>) {
  const cache = oldLoad();
  cache[id] = { ...d, savedAt: Date.now() };
  oldStore = JSON.stringify(cache);
}
function oldPreload(id: string) {
  return !!oldLoad()[id];
}

// ---- after ----
function cloningBackend(): WorkoutDetailBackend {
  const recs = new Map<string, { e: WorkoutDetailEntry; m: WorkoutDetailMeta }>();
  return {
    listMeta: async () => [...recs.values()].map((r) => ({ ...r.m })),
    get: async (_o, id) => (recs.has(id) ? structuredClone(recs.get(id)!.e) : undefined),
    put: async (_o, id, e, m) => void recs.set(id, { e: structuredClone(e), m }),
    touch: async () => {},
    remove: async (_o, ids) => ids.forEach((id) => recs.delete(id)),
    clearAll: async () => recs.clear()
  };
}
setCacheOwner('bench');
const be = cloningBackend();
__setWorkoutDetailBackend(be);
for (let i = 0; i < N; i++) await saveWorkoutDetailToCache(`w${i}`, data(i));
await preloadWorkoutDetail('w0'); // let the index load

const opts = { time: 1500 };

describe('hover preload (already cached)', () => {
  bench('before: parse whole blob', () => void oldPreload('w5'), opts);
  bench('after: index lookup', async () => void (await preloadWorkoutDetail('w5')), opts);
});

describe('open (read cached detail)', () => {
  bench('before: parse whole blob', () => void oldLoad().w5, opts);
  bench('after: memory hit', () => void getCachedWorkoutDetail('w19'), opts);
  bench('after: cold, one record read (structuredClone)', async () => void (await be.get('bench', 'w5')), opts);
});

describe('save one workout', () => {
  bench('before: parse + stringify whole blob', () => oldSave('w5', data(5)), opts);
  bench('after: one record write (structuredClone)', async () => void (await saveWorkoutDetailToCache('w5', data(5))), opts);
});
