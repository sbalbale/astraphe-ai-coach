import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const requestPushPermissionMock = vi.fn();
const initPushNotificationsMock = vi.fn();
vi.mock('$lib/services/pushNotifications', () => ({
  requestPushPermission: () => requestPushPermissionMock(),
  initPushNotifications: () => initPushNotificationsMock()
}));

import {
  PUSH_PRIMER_DISMISSED_KEY,
  PUSH_PRIMER_SNOOZE_DAYS,
  enablePushFromPrimer,
  pushPrimerSnoozed,
  shouldShowPushPrimer,
  snoozePushPrimer
} from './pushPrimer';

function memoryStore() {
  const data = new Map<string, string>();
  return {
    getItem: (k: string) => data.get(k) ?? null,
    setItem: (k: string, v: string) => void data.set(k, v),
    data
  };
}

const DAY = 86_400_000;
const NOW = Date.UTC(2026, 11, 31);

beforeEach(() => {
  requestPushPermissionMock.mockReset();
  initPushNotificationsMock.mockReset();
});

afterEach(() => vi.restoreAllMocks());

describe('shouldShowPushPrimer', () => {
  it('shows only when the OS has not been asked yet', () => {
    const store = memoryStore();
    expect(shouldShowPushPrimer('needs-permission', NOW, store)).toBe(true);
    for (const r of ['ok', 'skipped', 'unsupported', 'not-configured', 'no-service-worker', 'failed'] as const) {
      expect(shouldShowPushPrimer(r, NOW, store)).toBe(false);
    }
    expect(shouldShowPushPrimer(null, NOW, store)).toBe(false);
  });

  it('"Not now" hides it for the snooze window, then it can show again', () => {
    const store = memoryStore();
    snoozePushPrimer(NOW, store);
    expect(store.data.get(PUSH_PRIMER_DISMISSED_KEY)).toBe(String(NOW));
    expect(pushPrimerSnoozed(NOW + DAY, store)).toBe(true);
    expect(shouldShowPushPrimer('needs-permission', NOW + DAY, store)).toBe(false);
    expect(shouldShowPushPrimer('needs-permission', NOW + PUSH_PRIMER_SNOOZE_DAYS * DAY, store)).toBe(true);
  });

  it('ignores junk in storage and a missing store', () => {
    const store = memoryStore();
    store.setItem(PUSH_PRIMER_DISMISSED_KEY, 'garbage');
    expect(shouldShowPushPrimer('needs-permission', NOW, store)).toBe(true);
    expect(shouldShowPushPrimer('needs-permission', NOW, null)).toBe(true);
    expect(() => snoozePushPrimer(NOW, null)).not.toThrow();
  });

  it('survives a store that throws', () => {
    const store = {
      getItem: () => {
        throw new Error('blocked');
      },
      setItem: () => {
        throw new Error('blocked');
      }
    };
    expect(shouldShowPushPrimer('needs-permission', NOW, store)).toBe(true);
    expect(() => snoozePushPrimer(NOW, store)).not.toThrow();
  });
});

describe('enablePushFromPrimer', () => {
  it('asks the OS only now, then registers when allowed', async () => {
    requestPushPermissionMock.mockResolvedValue(true);
    initPushNotificationsMock.mockResolvedValue('ok');
    await expect(enablePushFromPrimer()).resolves.toBe('ok');
    expect(requestPushPermissionMock).toHaveBeenCalledTimes(1);
    expect(initPushNotificationsMock).toHaveBeenCalledTimes(1);
  });

  it('does not register when the user declines in the OS prompt', async () => {
    requestPushPermissionMock.mockResolvedValue(false);
    await expect(enablePushFromPrimer()).resolves.toBe('skipped');
    expect(initPushNotificationsMock).not.toHaveBeenCalled();
  });
});
