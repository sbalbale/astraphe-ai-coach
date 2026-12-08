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

/** The memo for the current user; rebuilt from storage whenever the user changed. */
function currentMemo(): Map<string, string> {
  const owner = getCacheOwner();
  if (owner !== memoOwner) {
    memoOwner = owner;
    memo = new Map(Object.entries(loadStored(owner)));
  }
  return memo;
}

export function getCachedSummary(day: string): string | undefined {
  return currentMemo().get(day);
}

export function deleteCachedSummary(day: string): void {
  currentMemo().delete(day);
}

export function setCachedSummary(day: string, content: string): void {
  const m = currentMemo();
  const summary = sanitizeAiSummary(content);
  if (!summary) return;
  m.set(day, summary);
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
  memoOwner = null;
  removeStorageKeysWithPrefix([KEY_PREFIX]);
}
