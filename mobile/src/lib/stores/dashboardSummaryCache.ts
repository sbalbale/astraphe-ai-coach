import { stripLeadingTimeOfDayGreeting } from '$lib/utils/greeting';
import { getCacheOwner, removeStorageKeysWithPrefix } from './cacheOwner';
import type { SummaryBasis } from '$lib/utils/summaryBasis';

/**
 * The dashboard's AI summary, cached per user and day (localStorage plus an in-memory
 * memo) so the card fills instantly on the next visit. Keyed by the user id: another
 * account on the same device never sees it, and nothing is cached while the user is
 * unknown.
 */
const KEY_PREFIX = 'astraphe:dashboard-ai-summary:';
const VERSION = 'v5'; // v5: entries carry the recovery row they quote
const MAX_DAYS = 14;

function storageKey(owner: string | null): string | null {
  return owner ? `${KEY_PREFIX}${VERSION}:${owner}` : null;
}

export function sanitizeAiSummary(content: string): string {
  return stripLeadingTimeOfDayGreeting(content);
}

/** A cached summary and the recovery row it quotes (see summaryBasis.ts). */
export type CachedSummary = { content: string; basis: SummaryBasis };

/**
 * Stored per day as `{ c: content, r: recovery date | null }`; a bare string is a summary
 * whose basis is unknown.
 */
type StoredSummary = string | { c: string; r?: string | null };

function fromStored(v: unknown): CachedSummary | null {
  const raw = typeof v === 'string' ? v : v && typeof v === 'object' && typeof (v as any).c === 'string' ? (v as any).c : null;
  if (raw === null) return null;
  const content = sanitizeAiSummary(raw);
  if (!content) return null;
  const r = typeof v === 'object' ? (v as any).r : undefined;
  return { content, basis: typeof r === 'string' || r === null ? r : undefined };
}

function toStored(entry: CachedSummary): StoredSummary {
  return entry.basis === undefined ? entry.content : { c: entry.content, r: entry.basis };
}

function loadStored(owner: string | null): Record<string, CachedSummary> {
  const key = storageKey(owner);
  if (!key || typeof localStorage === 'undefined') return {};
  try {
    const raw = localStorage.getItem(key);
    if (!raw) return {};
    const parsed = JSON.parse(raw);
    if (!parsed || typeof parsed !== 'object') return {};
    const out: Record<string, CachedSummary> = {};
    for (const [k, v] of Object.entries(parsed)) {
      const entry = fromStored(v);
      if (entry) out[k] = entry;
    }
    return out;
  } catch {
    return {};
  }
}

let memoOwner: string | null = null;
let memo = new Map<string, CachedSummary>();
// When this session last stored a server summary per day (memory only: a summary loaded
// from storage has no age, so the first visit of a session always revalidates it).
let storedAt = new Map<string, number>();

/** How long a just-fetched summary counts as current; navigation within it doesn't refetch. */
export const SUMMARY_FRESH_MS = 3 * 60_000;

/** The memo for the current user; rebuilt from storage whenever the user changed. */
function currentMemo(): Map<string, CachedSummary> {
  const owner = getCacheOwner();
  if (owner !== memoOwner) {
    memoOwner = owner;
    memo = new Map(Object.entries(loadStored(owner)));
    storedAt = new Map();
  }
  return memo;
}

export function getCachedSummary(day: string): string | undefined {
  return currentMemo().get(day)?.content;
}

/** The cached summary with the recovery row it quotes. */
export function getCachedSummaryEntry(day: string): CachedSummary | undefined {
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
 * `basis`: the recovery row the summary quotes (undefined: unknown).
 */
export function setCachedSummary(
  day: string,
  content: string,
  fetchedAt: number | false = Date.now(),
  basis: SummaryBasis = undefined
): void {
  const m = currentMemo();
  const summary = sanitizeAiSummary(content);
  if (!summary) return;
  const entry: CachedSummary = { content: summary, basis };
  m.set(day, entry);
  if (fetchedAt !== false) storedAt.set(day, fetchedAt);
  const key = storageKey(memoOwner);
  if (!key || typeof localStorage === 'undefined') return;
  try {
    const current: Record<string, StoredSummary> = {};
    for (const [k, v] of Object.entries(loadStored(memoOwner))) current[k] = toStored(v);
    current[day] = toStored(entry);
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
