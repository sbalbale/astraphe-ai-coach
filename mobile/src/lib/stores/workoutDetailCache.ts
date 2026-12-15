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

/** One cache per user (`<prefix><user id>`); nothing is cached while the user is unknown. */
const CACHE_PREFIX = 'astraphe:workout-detail:';
const CACHE_VERSION = 'v3';

function cacheKey(): string | null {
  const owner = getCacheOwner();
  return owner ? `${CACHE_PREFIX}${CACHE_VERSION}:${owner}` : null;
}
const CACHE_TTL_MS = 7 * 24 * 60 * 60 * 1000; // 7 days
const MAX_ENTRIES = 20;

export interface WorkoutDetailEntry {
  savedAt: number;
  streams: ActivityStreams | null;
  laps: ActivityLap[];
  intervals: ActivityIntervals | null;
  zones: ActivityZones | null;
}

export type WorkoutDetailCache = Record<string, WorkoutDetailEntry>;

export function loadWorkoutDetailCache(): WorkoutDetailCache {
  if (!browser) return {};
  const key = cacheKey();
  if (!key) return {};
  try {
    const raw = localStorage.getItem(key);
    if (!raw) return {};
    const parsed = JSON.parse(raw) as WorkoutDetailCache;
    
    // Cleanup expired entries
    const now = Date.now();
    const clean: WorkoutDetailCache = {};
    let hasChanges = false;
    for (const [id, entry] of Object.entries(parsed)) {
      if (now - entry.savedAt < CACHE_TTL_MS) {
        clean[id] = entry;
      } else {
        hasChanges = true;
      }
    }
    
    if (hasChanges) {
      saveRawCache(clean, key);
    }
    
    return clean;
  } catch {
    return {};
  }
}

function saveRawCache(cache: WorkoutDetailCache, key: string): void {
  if (!browser) return;
  try {
    localStorage.setItem(key, JSON.stringify(cache));
  } catch (e) {
    if (e instanceof Error && e.name === 'QuotaExceededError') {
      // Evict oldest half and retry once
      const sorted = Object.entries(cache).sort((a, b) => a[1].savedAt - b[1].savedAt);
      const half = Math.floor(sorted.length / 2);
      const reduced = Object.fromEntries(sorted.slice(half));
      try {
        localStorage.setItem(key, JSON.stringify(reduced));
      } catch {
        // give up
      }
    }
  }
}

export function saveWorkoutDetailToCache(
  workoutId: string,
  data: Pick<ActivityDetail, 'streams' | 'laps' | 'intervals' | 'zones'>
): void {
  if (!browser) return;
  const key = cacheKey();
  if (!key) return;
  const cache = loadWorkoutDetailCache();
  
  cache[workoutId] = {
    ...data,
    savedAt: Date.now()
  };
  
  // LRU Eviction
  const entries = Object.entries(cache);
  if (entries.length > MAX_ENTRIES) {
    const sorted = entries.sort((a, b) => a[1].savedAt - b[1].savedAt);
    const reduced = Object.fromEntries(sorted.slice(entries.length - MAX_ENTRIES));
    saveRawCache(reduced, key);
  } else {
    saveRawCache(cache, key);
  }
}

export function clearWorkoutDetailFromCache(workoutId: string): void {
  if (!browser) return;
  const key = cacheKey();
  const cache = loadWorkoutDetailCache();
  if (key && cache[workoutId]) {
    delete cache[workoutId];
    saveRawCache(cache, key);
  }
}

/** Every user's cached workout detail, including the old unkeyed v2 cache. */
export function clearAllWorkoutDetailCache(): void {
  if (!browser) return;
  removeStorageKeysWithPrefix([CACHE_PREFIX]);
}

const activePreloads = new Set<string>();

export async function preloadWorkoutDetail(workoutId: string): Promise<void> {
  if (!browser || !workoutId) return;
  if (activePreloads.has(workoutId)) return;

  const cache = loadWorkoutDetailCache();
  if (cache[workoutId]) return; // Already cached

  const key = cacheKey();
  if (!key) return;
  activePreloads.add(workoutId);
  try {
    const detail = await getActivityDetail(workoutId);
    // The account changed while this was loading: don't file it under the new user.
    if (cacheKey() !== key) return;
    saveWorkoutDetailToCache(workoutId, {
      streams: detail.streams,
      laps: detail.laps ?? [],
      intervals: detail.intervals,
      zones: detail.zones,
    });
  } catch (e) {
    reportError(e, 'workoutCache.preload', 'warning');
  } finally {
    activePreloads.delete(workoutId);
  }
}
