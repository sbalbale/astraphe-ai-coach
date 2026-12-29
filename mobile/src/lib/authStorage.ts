import { Capacitor } from '@capacitor/core';
import { KeychainAccess, SecureStorage } from '@aparajita/capacitor-secure-storage';

/**
 * Where the Supabase session lives.
 *
 * Web: localStorage, as before (supabase-js's default; no adapter is passed).
 * Native (Capacitor iOS): the Keychain, through @aparajita/capacitor-secure-storage, so the
 * refresh token is not readable by script in the web view's localStorage. If the plugin is
 * not in the native build (e.g. `npx cap sync ios` not run yet) we keep localStorage.
 *
 * Migration: when a key is read on native and localStorage still has a value for it, the
 * value is copied into the Keychain and removed from localStorage, so users who were
 * signed in before this update stay signed in.
 */

/** The subset of the secure-storage plugin we use (mockable in tests). */
export interface SecureKeyValueStore {
  getItem(key: string): Promise<string | null>;
  setItem(key: string, value: string): Promise<void>;
  removeItem(key: string): Promise<void>;
  keys(): Promise<string[]>;
  setDefaultKeychainAccess?(access: KeychainAccess): Promise<void>;
}

/** Same shape as supabase-js's SupportedStorage (async methods are allowed). */
export interface AuthStorage {
  getItem(key: string): Promise<string | null>;
  setItem(key: string, value: string): Promise<void>;
  removeItem(key: string): Promise<void>;
  /** Remove every Supabase auth item (session, user, PKCE verifier) from all stores. */
  clear(): Promise<void>;
}

/**
 * Set in localStorage once the Keychain store has been set up on this install. The Keychain
 * outlives an app uninstall on iOS but localStorage does not, so a missing marker with no
 * session in localStorage means a fresh install: any auth items left in the Keychain by a
 * previous install are dropped instead of silently signing the user back in.
 */
export const KEYCHAIN_MARKER = 'astraphe:auth-keychain';

/** supabase-js keys: `sb-<ref>-auth-token`, plus `-user` and `-code-verifier` suffixes. */
export function isAuthKey(key: string | null | undefined): key is string {
  return !!key && key.startsWith('sb-') && key.includes('auth-token');
}

function localAuthKeys(local: Storage): string[] {
  const keys: string[] = [];
  for (let i = 0; i < local.length; i++) {
    const key = local.key(i);
    if (isAuthKey(key)) keys.push(key);
  }
  return keys;
}

function removeLocalAuthKeys(local: Storage | null) {
  if (!local) return;
  for (const key of localAuthKeys(local)) local.removeItem(key);
}

async function removeSecureAuthKeys(secure: SecureKeyValueStore) {
  const keys = await secure.keys();
  await Promise.all(keys.filter(isAuthKey).map((k) => secure.removeItem(k)));
}

export function createKeychainAuthStorage(
  secure: SecureKeyValueStore,
  local: Storage | null,
): AuthStorage {
  let ready: Promise<void> | null = null;

  function prepare(): Promise<void> {
    ready ??= (async () => {
      try {
        // Readable after the first unlock so a token refresh in the background works;
        // never synced to iCloud or restored onto another device.
        await secure.setDefaultKeychainAccess?.(KeychainAccess.afterFirstUnlockThisDeviceOnly);
      } catch {
        // keep the plugin default
      }
      if (!local || local.getItem(KEYCHAIN_MARKER)) return;
      try {
        if (localAuthKeys(local).length === 0) await removeSecureAuthKeys(secure);
      } catch {
        // best-effort
      }
      local.setItem(KEYCHAIN_MARKER, '1');
    })();
    return ready;
  }

  return {
    async getItem(key) {
      await prepare();
      // A value in localStorage is either a pre-update session (migration) or a write made
      // while the Keychain was failing; either way it is newer than any Keychain copy, since
      // every successful Keychain write removes it. Move it in and use it.
      const pending = local?.getItem(key) ?? null;
      if (pending !== null) {
        try {
          await secure.setItem(key, pending);
          local?.removeItem(key);
        } catch {
          // Keychain write failed: leave it in localStorage and try again next read.
        }
        return pending;
      }
      try {
        return await secure.getItem(key);
      } catch {
        return null;
      }
    },

    async setItem(key, value) {
      await prepare();
      try {
        await secure.setItem(key, value);
        local?.removeItem(key);
      } catch {
        // Fall back to localStorage; getItem reads localStorage first, so this newer value
        // wins over any older (already rotated) Keychain copy. Drop that copy anyway.
        local?.setItem(key, value);
        try {
          await secure.removeItem(key);
        } catch {
          // ignore
        }
      }
    },

    async removeItem(key) {
      await prepare();
      try {
        await secure.removeItem(key);
      } catch {
        // ignore
      }
      local?.removeItem(key);
    },

    async clear() {
      await prepare();
      try {
        await removeSecureAuthKeys(secure);
      } catch {
        // ignore
      }
      removeLocalAuthKeys(local);
    },
  };
}

function browserLocalStorage(): Storage | null {
  try {
    return typeof localStorage === 'undefined' ? null : localStorage;
  } catch {
    return null;
  }
}

/**
 * True only when the native build includes the plugin. `Capacitor.isPluginAvailable()` is
 * not enough: it also returns true when only the plugin's JS shim is registered for the
 * platform, which is the case before `npx cap sync ios` and a native rebuild.
 */
export function nativeKeychainAvailable(cap: typeof Capacitor = Capacitor): boolean {
  try {
    if (!cap.isNativePlatform()) return false;
    const headers = (cap as unknown as { PluginHeaders?: readonly { name: string }[] }).PluginHeaders;
    return !!headers?.some((h) => h.name === 'SecureStorage');
  } catch {
    return false;
  }
}

/** Keychain-backed storage on native when the plugin is installed; null means use the default. */
export const nativeAuthStorage: AuthStorage | null = nativeKeychainAvailable()
  ? createKeychainAuthStorage(SecureStorage, browserLocalStorage())
  : null;

/** Clear the stored Supabase session from every store (Keychain on native, and localStorage). */
export async function clearStoredAuthSession(): Promise<void> {
  if (nativeAuthStorage) await nativeAuthStorage.clear();
  else removeLocalAuthKeys(browserLocalStorage());
}
