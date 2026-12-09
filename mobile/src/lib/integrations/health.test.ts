import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const isNativePlatformMock = vi.fn();
const getPlatformMock = vi.fn(() => 'ios');
const requestAuthorizationMock = vi.fn();
vi.mock('@capacitor/core', () => ({
  Capacitor: {
    isNativePlatform: () => isNativePlatformMock(),
    getPlatform: () => getPlatformMock()
  }
}));
vi.mock('@interval-health/capacitor-health', () => ({
  Health: { requestAuthorization: (...args: unknown[]) => requestAuthorizationMock(...args) }
}));

const apiPostMock = vi.fn();
vi.mock('../api', () => ({
  api: { post: (...args: unknown[]) => apiPostMock(...args) }
}));

import { HealthIntegration } from './health';

beforeEach(() => {
  isNativePlatformMock.mockReset();
  requestAuthorizationMock.mockReset();
  apiPostMock.mockReset();
});

afterEach(() => {
  vi.restoreAllMocks();
});

describe('HealthIntegration.isAvailable', () => {
  it('mirrors Capacitor.isNativePlatform', () => {
    isNativePlatformMock.mockReturnValue(true);
    expect(HealthIntegration.isAvailable()).toBe(true);
    isNativePlatformMock.mockReturnValue(false);
    expect(HealthIntegration.isAvailable()).toBe(false);
  });
});

describe('HealthIntegration.requestPermissions', () => {
  it('simulates success on the web', async () => {
    isNativePlatformMock.mockReturnValue(false);
    expect(await HealthIntegration.requestPermissions()).toBe(true);
  });

  it('requests native authorization and returns true on success', async () => {
    isNativePlatformMock.mockReturnValue(true);
    requestAuthorizationMock.mockResolvedValue(undefined);
    expect(await HealthIntegration.requestPermissions()).toBe(true);
    expect(requestAuthorizationMock).toHaveBeenCalledWith({
      read: ['sleep', 'heartRate', 'workout'],
      write: []
    });
  });

  it('returns false when native authorization throws', async () => {
    isNativePlatformMock.mockReturnValue(true);
    requestAuthorizationMock.mockRejectedValue(new Error('denied'));
    expect(await HealthIntegration.requestPermissions()).toBe(false);
  });
});

describe('HealthIntegration.syncRecentData', () => {
  it("doesn't call the API (there is no HealthKit ingest yet)", async () => {
    for (const native of [false, true]) {
      isNativePlatformMock.mockReturnValue(native);
      expect(await HealthIntegration.syncRecentData()).toBeNull();
    }
    expect(apiPostMock).not.toHaveBeenCalled();
  });
});
