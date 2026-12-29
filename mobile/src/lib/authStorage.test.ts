import { beforeEach, describe, expect, it, vi } from 'vitest';
import { KeychainAccess } from '@aparajita/capacitor-secure-storage';
import {
  KEYCHAIN_MARKER,
  clearStoredAuthSession,
  createKeychainAuthStorage,
  isAuthKey,
  nativeAuthStorage,
  nativeKeychainAvailable,
  type SecureKeyValueStore,
} from './authStorage';

const KEY = 'sb-abc-auth-token';
const SESSION = '{"access_token":"a","refresh_token":"r"}';

function fakeKeychain(initial: Record<string, string> = {}) {
  const data = new Map(Object.entries(initial));
  const store = {
    data,
    getItem: vi.fn(async (k: string) => data.get(k) ?? null),
    setItem: vi.fn(async (k: string, v: string) => void data.set(k, v)),
    removeItem: vi.fn(async (k: string) => void data.delete(k)),
    keys: vi.fn(async () => [...data.keys()]),
    setDefaultKeychainAccess: vi.fn(async () => {}),
  } satisfies SecureKeyValueStore & { data: Map<string, string> };
  return store;
}

beforeEach(() => {
  localStorage.clear();
});

describe('isAuthKey', () => {
  it('matches supabase-js session, user and PKCE verifier keys only', () => {
    expect(isAuthKey(KEY)).toBe(true);
    expect(isAuthKey(`${KEY}-user`)).toBe(true);
    expect(isAuthKey(`${KEY}-code-verifier`)).toBe(true);
    expect(isAuthKey('astraphe:pending-auth-email')).toBe(false);
    expect(isAuthKey(null)).toBe(false);
  });
});

describe('createKeychainAuthStorage', () => {
  it('migrates an existing localStorage session into the Keychain on first read', async () => {
    localStorage.setItem(KEY, SESSION);
    const kc = fakeKeychain();
    const storage = createKeychainAuthStorage(kc, localStorage);

    expect(await storage.getItem(KEY)).toBe(SESSION);
    expect(kc.data.get(KEY)).toBe(SESSION);
    expect(localStorage.getItem(KEY)).toBeNull();
    // The upgrading user's session was there, so the Keychain is not wiped.
    expect(localStorage.getItem(KEYCHAIN_MARKER)).toBe('1');
    expect(await storage.getItem(KEY)).toBe(SESSION);
  });

  it('keeps the localStorage copy when the Keychain write fails', async () => {
    localStorage.setItem(KEY, SESSION);
    const kc = fakeKeychain();
    kc.setItem.mockRejectedValueOnce(new Error('osError'));
    const storage = createKeychainAuthStorage(kc, localStorage);

    expect(await storage.getItem(KEY)).toBe(SESSION);
    expect(localStorage.getItem(KEY)).toBe(SESSION);
  });

  it('returns null when the Keychain read throws and localStorage is empty', async () => {
    localStorage.setItem(KEYCHAIN_MARKER, '1');
    const kc = fakeKeychain();
    kc.getItem.mockRejectedValueOnce(new Error('osError'));
    expect(await createKeychainAuthStorage(kc, localStorage).getItem(KEY)).toBeNull();
  });

  it('prefers a newer localStorage value over the Keychain and moves it in', async () => {
    localStorage.setItem(KEYCHAIN_MARKER, '1');
    localStorage.setItem(KEY, SESSION);
    const kc = fakeKeychain({ [KEY]: 'rotated-away' });
    const storage = createKeychainAuthStorage(kc, localStorage);
    expect(await storage.getItem(KEY)).toBe(SESSION);
    expect(kc.data.get(KEY)).toBe(SESSION);
    expect(localStorage.getItem(KEY)).toBeNull();
  });

  it('reads the Keychain when localStorage has nothing', async () => {
    localStorage.setItem(KEYCHAIN_MARKER, '1');
    const storage = createKeychainAuthStorage(fakeKeychain({ [KEY]: SESSION }), localStorage);
    expect(await storage.getItem(KEY)).toBe(SESSION);
  });

  it('returns null when neither store has the key', async () => {
    const storage = createKeychainAuthStorage(fakeKeychain(), localStorage);
    expect(await storage.getItem(KEY)).toBeNull();
  });

  it('writes to the Keychain and drops any localStorage copy', async () => {
    localStorage.setItem(KEYCHAIN_MARKER, '1');
    localStorage.setItem(KEY, 'old');
    const kc = fakeKeychain();
    const storage = createKeychainAuthStorage(kc, localStorage);

    await storage.setItem(KEY, SESSION);
    expect(kc.data.get(KEY)).toBe(SESSION);
    expect(localStorage.getItem(KEY)).toBeNull();
  });

  it('falls back to localStorage on a failed write and removes the stale Keychain copy', async () => {
    localStorage.setItem(KEYCHAIN_MARKER, '1');
    const kc = fakeKeychain({ [KEY]: 'rotated-away' });
    kc.setItem.mockRejectedValueOnce(new Error('osError'));
    const storage = createKeychainAuthStorage(kc, localStorage);

    await storage.setItem(KEY, SESSION);
    expect(localStorage.getItem(KEY)).toBe(SESSION);
    expect(kc.data.has(KEY)).toBe(false);
    expect(await storage.getItem(KEY)).toBe(SESSION);
  });

  it('still reads the newer value when the Keychain cannot be written or cleaned up', async () => {
    localStorage.setItem(KEYCHAIN_MARKER, '1');
    const kc = fakeKeychain({ [KEY]: 'rotated-away' });
    kc.setItem.mockRejectedValue(new Error('osError'));
    kc.removeItem.mockRejectedValue(new Error('osError'));
    const storage = createKeychainAuthStorage(kc, localStorage);

    await storage.setItem(KEY, SESSION);
    expect(await storage.getItem(KEY)).toBe(SESSION);
    expect(localStorage.getItem(KEY)).toBe(SESSION);
  });

  it('removeItem clears both stores (sign-out)', async () => {
    localStorage.setItem(KEYCHAIN_MARKER, '1');
    localStorage.setItem(KEY, SESSION);
    const kc = fakeKeychain({ [KEY]: SESSION });
    const storage = createKeychainAuthStorage(kc, localStorage);

    await storage.removeItem(KEY);
    expect(kc.data.has(KEY)).toBe(false);
    expect(localStorage.getItem(KEY)).toBeNull();
  });

  it('removeItem still clears localStorage if the Keychain throws', async () => {
    localStorage.setItem(KEYCHAIN_MARKER, '1');
    localStorage.setItem(KEY, SESSION);
    const kc = fakeKeychain();
    kc.removeItem.mockRejectedValueOnce(new Error('osError'));
    await createKeychainAuthStorage(kc, localStorage).removeItem(KEY);
    expect(localStorage.getItem(KEY)).toBeNull();
  });

  it('clear() removes every auth item from both stores and nothing else', async () => {
    localStorage.setItem(KEYCHAIN_MARKER, '1');
    localStorage.setItem(`${KEY}-code-verifier`, 'v');
    localStorage.setItem('astraphe:other', 'keep');
    const kc = fakeKeychain({ [KEY]: SESSION, [`${KEY}-user`]: '{}', 'unrelated': 'keep' });
    await createKeychainAuthStorage(kc, localStorage).clear();

    expect([...kc.data.keys()]).toEqual(['unrelated']);
    expect(localStorage.getItem(`${KEY}-code-verifier`)).toBeNull();
    expect(localStorage.getItem('astraphe:other')).toBe('keep');
  });

  it('drops a Keychain session left behind by a previous install', async () => {
    // Fresh install: no marker and no session in localStorage, but the Keychain survived.
    const kc = fakeKeychain({ [KEY]: SESSION });
    const storage = createKeychainAuthStorage(kc, localStorage);

    expect(await storage.getItem(KEY)).toBeNull();
    expect(kc.data.has(KEY)).toBe(false);
    expect(localStorage.getItem(KEYCHAIN_MARKER)).toBe('1');
  });

  it('does not wipe the Keychain once the marker is set', async () => {
    localStorage.setItem(KEYCHAIN_MARKER, '1');
    const kc = fakeKeychain({ [KEY]: SESSION });
    expect(await createKeychainAuthStorage(kc, localStorage).getItem(KEY)).toBe(SESSION);
  });

  it('sets device-only, after-first-unlock Keychain access once', async () => {
    const kc = fakeKeychain();
    const storage = createKeychainAuthStorage(kc, localStorage);
    await storage.getItem(KEY);
    await storage.setItem(KEY, SESSION);
    expect(kc.setDefaultKeychainAccess).toHaveBeenCalledTimes(1);
    expect(kc.setDefaultKeychainAccess).toHaveBeenCalledWith(KeychainAccess.afterFirstUnlockThisDeviceOnly);
  });

  it('works without localStorage', async () => {
    const kc = fakeKeychain();
    const storage = createKeychainAuthStorage(kc, null);
    await storage.setItem(KEY, SESSION);
    expect(await storage.getItem(KEY)).toBe(SESSION);
    await storage.clear();
    expect(kc.data.size).toBe(0);
  });
});

describe('nativeKeychainAvailable', () => {
  const cap = (native: boolean, headers?: { name: string }[]) =>
    ({ isNativePlatform: () => native, PluginHeaders: headers }) as never;

  it('is false on web', () => {
    expect(nativeKeychainAvailable(cap(false, [{ name: 'SecureStorage' }]))).toBe(false);
  });

  it('is false on native when the plugin is not in the native build', () => {
    expect(nativeKeychainAvailable(cap(true, [{ name: 'App' }]))).toBe(false);
    expect(nativeKeychainAvailable(cap(true))).toBe(false);
  });

  it('is true on native when the plugin header is present', () => {
    expect(nativeKeychainAvailable(cap(true, [{ name: 'SecureStorage' }]))).toBe(true);
  });
});

describe('web defaults', () => {
  it('uses no adapter on web (supabase-js keeps localStorage)', () => {
    expect(nativeAuthStorage).toBeNull();
  });

  it('clearStoredAuthSession removes auth items from localStorage on web', async () => {
    localStorage.setItem(KEY, SESSION);
    localStorage.setItem('astraphe:other', 'keep');
    await clearStoredAuthSession();
    expect(localStorage.getItem(KEY)).toBeNull();
    expect(localStorage.getItem('astraphe:other')).toBe('keep');
  });
});
