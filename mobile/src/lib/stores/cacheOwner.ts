/**
 * Which user the per-user localStorage caches (AI summary, workout detail) belong to.
 * Caches are keyed by this id and write nothing while it is unknown, so a second account
 * on a shared device never reads the first one's cached data, even across reloads.
 */
const OWNER_KEY = 'astraphe:cache-owner';

function readStoredOwner(): string | null {
  if (typeof localStorage === 'undefined') return null;
  try {
    return localStorage.getItem(OWNER_KEY) || null;
  } catch {
    return null;
  }
}

let owner: string | null = readStoredOwner();

export function getCacheOwner(): string | null {
  return owner;
}

/** The owner recorded in storage (the user of the last session on this device). */
export function getStoredCacheOwner(): string | null {
  return readStoredOwner();
}

export function setCacheOwner(uid: string | null): void {
  owner = uid;
  if (typeof localStorage === 'undefined') return;
  try {
    if (uid) localStorage.setItem(OWNER_KEY, uid);
    else localStorage.removeItem(OWNER_KEY);
  } catch {
    // ignore
  }
}

/** Remove every localStorage key starting with one of the prefixes. */
export function removeStorageKeysWithPrefix(prefixes: string[]): void {
  if (typeof localStorage === 'undefined') return;
  try {
    const doomed: string[] = [];
    for (let i = 0; i < localStorage.length; i++) {
      const k = localStorage.key(i);
      if (k && prefixes.some((p) => k.startsWith(p))) doomed.push(k);
    }
    for (const k of doomed) localStorage.removeItem(k);
  } catch {
    // ignore
  }
}
