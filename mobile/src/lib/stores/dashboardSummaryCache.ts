import { stripLeadingTimeOfDayGreeting } from '$lib/utils/greeting';
import { getCacheOwner, removeStorageKeysWithPrefix } from './cacheOwner';

/**
 * The dashboard's AI summary, cached per user and day (localStorage plus an in-memory
 * memo) so the card fills instantly on the next visit. Keyed by the user id: another
 * account on the same device never sees it, and nothing is cached while the user is
 * unknown.
 */
const KEY_PREFIX = 'astraphe:dashboard-ai-summary:';
const VERSION = 'v4';
const MAX_DAYS = 14;

function storageKey(owner: string | null): string | null {
  return owner ? `${KEY_PREFIX}${VERSION}:${owner}` : null;
}

export function sanitizeAiSummary(content: string): string {
  return stripLeadingTimeOfDayGreeting(content);
}

function loadStored(owner: string | null): Record<string, string> {
  const key = storageKey(owner);
  if (!key || typeof localStorage === 'undefined') return {};
  try {
    const raw = localStorage.getItem(key);
    if (!raw) return {};
    const parsed = JSON.parse(raw);
    if (!parsed || typeof parsed !== 'object') return {};
    const out: Record<string, string> = {};
    for (const [k, v] of Object.entries(parsed)) {
      if (typeof v === 'string') {
        const summary = sanitizeAiSummary(v);
        if (summary) out[k] = summary;
      }
    }
    return out;
  } catch {
    return {};
  }
}

let memoOwner: string | null = null;
let memo = new Map<string, string>();
// When this session last stored a server summary per day (memory only: a summary loaded
// from storage has no age, so the first visit of a session always revalidates it).
let storedAt = new Map<string, number>();

/** How long a just-fetched summary counts as current; navigation within it doesn't refetch. */
export const SUMMARY_FRESH_MS = 3 * 60_000;

/** The memo for the current user; rebuilt from storage whenever the user changed. */
function currentMemo(): Map<string, string> {
  const owner = getCacheOwner();
  if (owner !== memoOwner) {
    memoOwner = owner;
    memo = new Map(Object.entries(loadStored(owner)));
    storedAt = new Map();
  }
  return memo;
}

export function getCachedSummary(day: string): string | undefined {
  return currentMemo().get(day);
}

/**
 * True when this session stored `day`'s summary from the server less than `maxAgeMs` ago,
 * and not before `notBefore` (e.g. the last forced data reload: a summary fetched before a
 * workout was logged is out of date however young it is). Only non-provisional summaries
 * are stored (the dashboard skips fallback/stale ones).
 */
export function isCachedSummaryFresh(
  day: string,
  { now = Date.now(), maxAgeMs = SUMMARY_FRESH_MS, notBefore = 0 }: { now?: number; maxAgeMs?: number; notBefore?: number } = {}
): boolean {
  const m = currentMemo();
  const at = storedAt.get(day);
  return at !== undefined && m.has(day) && at >= notBefore && now - at < maxAgeMs;
}

export function deleteCachedSummary(day: string): void {
  currentMemo().delete(day);
  storedAt.delete(day);
}

/**
 * `fetchedAt`: when the server request for this summary was *sent* (its freshness counts
 * from then, so a slow response can't look newer than data that changed while it was in
 * flight). `false` re-stores a value already cached (it doesn't make it fresh).
 */
export function setCachedSummary(day: string, content: string, fetchedAt: number | false = Date.now()): void {
  const m = currentMemo();
  const summary = sanitizeAiSummary(content);
  if (!summary) return;
  m.set(day, summary);
  if (fetchedAt !== false) storedAt.set(day, fetchedAt);
  const key = storageKey(memoOwner);
  if (!key || typeof localStorage === 'undefined') return;
  try {
    const current = loadStored(memoOwner);
    current[day] = summary;
    // Keep only the last 14 days to bound size.
    const keys = Object.keys(current).sort();
    while (keys.length > MAX_DAYS) delete current[keys.shift()!];
    localStorage.setItem(key, JSON.stringify(current));
  } catch {
    // ignore quota errors
  }
}

/** Forget every user's cached summary, in memory and in storage (incl. the old v3 key). */
export function clearDashboardSummaryCache(): void {
  memo = new Map();
  storedAt = new Map();
  memoOwner = null;
  removeStorageKeysWithPrefix([KEY_PREFIX]);
}
