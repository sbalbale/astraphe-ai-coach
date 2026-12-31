import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const isNativePlatformMock = vi.fn(() => true);
const getPlatformMock = vi.fn(() => 'ios');
const requestAuthorizationMock = vi.fn();
const readSamplesMock = vi.fn();
const saveSampleMock = vi.fn();
vi.mock('@capacitor/core', () => ({
  Capacitor: {
    isNativePlatform: () => isNativePlatformMock(),
    getPlatform: () => getPlatformMock()
  }
}));
vi.mock('@interval-health/capacitor-health', () => ({
  Health: {
    requestAuthorization: (...args: unknown[]) => requestAuthorizationMock(...args),
    readSamples: (...args: unknown[]) => readSamplesMock(...args),
    saveSample: (...args: unknown[]) => saveSampleMock(...args)
  }
}));

const apiPostMock = vi.fn();
vi.mock('$lib/api', () => ({
  api: { post: (...args: unknown[]) => apiPostMock(...args) }
}));
vi.mock('$lib/clientLog', () => ({ reportError: vi.fn() }));

import {
  HEALTHKIT_READ_TYPES,
  HealthIntegration,
  buildSyncPayload,
  connectAppleHealth,
  syncWindowStart
} from './health';
import { HEALTHKIT_DEVICE_KEY, HEALTHKIT_LAST_SYNC_KEY } from './healthSyncState';

const DAY = 86_400_000;

const RAW = {
  heart: [
    { date: '2026-12-30', restingBpm: 52, hrv: 61.234, avgBpm: 70, vo2Max: 50 },
    { date: '2026-12-31', avgBpm: 71 } // nothing used: no day
  ],
  sleep: [
    {
      date: '2026-12-30',
      // Day totals include the nap; the night is built from its own segments.
      totalSleepHours: 8,
      deepSleep: 1.5,
      remSleep: 1.5,
      coreSleep: 5,
      mergedSessions: [
        {
          start: '2026-12-29T13:00:00Z', end: '2026-12-29T13:30:00Z', // a nap
          segments: [{ start: '2026-12-29T13:00:00Z', end: '2026-12-29T13:30:00Z', stage: 'HKCategoryValueSleepAnalysisAsleepCore' }]
        },
        {
          start: '2026-12-29T22:30:00Z', end: '2026-12-30T06:30:00Z',
          segments: [
            { start: '2026-12-29T22:30:00Z', end: '2026-12-29T23:30:00Z', stage: 'HKCategoryValueSleepAnalysisAsleepCore' },
            { start: '2026-12-29T23:30:00Z', end: '2026-12-30T00:42:00Z', stage: 'HKCategoryValueSleepAnalysisAsleepDeep' },
            // A second recorder overlapping the first: counted once.
            { start: '2026-12-29T23:30:00Z', end: '2026-12-30T00:00:00Z', stage: 'HKCategoryValueSleepAnalysisAsleepCore' },
            { start: '2026-12-30T00:42:00Z', end: '2026-12-30T01:12:00Z', stage: 'HKCategoryValueSleepAnalysisAwake' },
            { start: '2026-12-30T01:12:00Z', end: '2026-12-30T03:00:00Z', stage: 'HKCategoryValueSleepAnalysisAsleepREM' },
            { start: '2026-12-30T03:00:00Z', end: '2026-12-30T06:30:00Z', stage: 'HKCategoryValueSleepAnalysisAsleepCore' }
          ]
        }
      ]
    }
  ],
  workouts: [
    {
      date: '2026-12-30', type: 'Running', duration: 45, distance: 5, calories: 500,
      avgHeartRate: 150, maxHeartRate: 172, source: 'Apple Watch',
      startDate: '2026-12-30T07:00:00Z', endDate: '2026-12-30T07:45:00Z', durationSeconds: 2700, uuid: 'U-1'
    },
    { date: '2026-12-30', type: 'Cycling', duration: 60 } // unpatched plugin: no start, skipped
  ],
  weight: [{ dataType: 'weight', value: 70.4, unit: 'kilogram', startDate: '2026-12-30T07:10:00Z', endDate: '2026-12-30T07:10:00Z' }]
};

beforeEach(() => {
  isNativePlatformMock.mockReset().mockReturnValue(true);
  getPlatformMock.mockReset().mockReturnValue('ios');
  requestAuthorizationMock.mockReset();
  readSamplesMock.mockReset();
  saveSampleMock.mockReset();
  apiPostMock.mockReset();
  localStorage.clear();
});

afterEach(() => {
  vi.useRealTimers();
});

describe('HealthIntegration.isAvailable', () => {
  it('is true only in the native iOS app', () => {
    expect(HealthIntegration.isAvailable()).toBe(true);
    getPlatformMock.mockReturnValue('android');
    expect(HealthIntegration.isAvailable()).toBe(false);
    isNativePlatformMock.mockReturnValue(false);
    getPlatformMock.mockReturnValue('web');
    expect(HealthIntegration.isAvailable()).toBe(false);
  });
});

describe('HealthIntegration.requestPermissions', () => {
  it('is false off iOS without prompting (no simulated success on the web)', async () => {
    isNativePlatformMock.mockReturnValue(false);
    expect(await HealthIntegration.requestPermissions()).toBe(false);
    expect(requestAuthorizationMock).not.toHaveBeenCalled();
  });

  it('asks to read sleep, heart, workouts and weight, and never to write', async () => {
    requestAuthorizationMock.mockResolvedValue({});
    expect(await HealthIntegration.requestPermissions()).toBe(true);
    expect(requestAuthorizationMock).toHaveBeenCalledWith({ read: HEALTHKIT_READ_TYPES, write: [] });
    expect(HEALTHKIT_READ_TYPES).toEqual(['sleep', 'heart', 'workout', 'weight']);
  });

  it('returns false when native authorization throws', async () => {
    requestAuthorizationMock.mockRejectedValue(new Error('denied'));
    expect(await HealthIntegration.requestPermissions()).toBe(false);
  });
});

describe('buildSyncPayload', () => {
  it('converts the plugin output to the sync payload', () => {
    const p = buildSyncPayload(RAW);
    expect(p.days).toEqual([
      {
        date: '2026-12-30',
        resting_hr: 52,
        hrv_ms: 61.234,
        sleep: {
          start: '2026-12-29T22:30:00Z',
          end: '2026-12-30T06:30:00Z',
          asleep_min: 450,
          deep_min: 72,
          rem_min: 108,
          core_min: 270
        }
      }
    ]);
    expect(p.workouts).toEqual([
      {
        uuid: 'U-1', activity_type: 'Running', start: '2026-12-30T07:00:00Z', end: '2026-12-30T07:45:00Z',
        duration_s: 2700, distance_m: 8047, calories: 500, avg_hr: 150, max_hr: 172
      }
    ]);
    expect(p.weigh_ins).toHaveLength(1);
    expect(p.weigh_ins[0]).toMatchObject({ measured_at: '2026-12-30T07:10:00Z', weight_kg: 70.4 });
    expect(p.weigh_ins[0].date).toMatch(/^2026-12-(29|30|31)$/); // local day of the reading
  });

  it('handles unstaged sleep (third-party apps)', () => {
    const p = buildSyncPayload({
      heart: [], workouts: [], weight: [],
      sleep: [{
        date: '2026-12-30',
        mergedSessions: [{
          start: '2026-12-29T23:00:00Z', end: '2026-12-30T07:00:00Z',
          segments: [{ start: '2026-12-29T23:00:00Z', end: '2026-12-30T06:00:00Z', stage: 'HKCategoryValueSleepAnalysisAsleepUnspecified' }]
        }]
      }]
    });
    expect(p.days[0].sleep).toEqual({ start: '2026-12-29T23:00:00Z', end: '2026-12-30T07:00:00Z', asleep_min: 420 });
  });

  it('drops days before the window (their sleep may be only partly read)', () => {
    const p = buildSyncPayload(RAW, '2026-12-31');
    expect(p.days).toEqual([]);
    expect(p.workouts).toHaveLength(1); // workouts and weigh-ins carry exact times
  });

  it('caps each list at what the server saves per sync, newest kept', () => {
    const weight = Array.from({ length: 250 }, (_, i) => ({ value: 70, startDate: new Date(Date.UTC(2026, 11, 1) + i * 3_600_000).toISOString() }));
    const p = buildSyncPayload({ heart: [], sleep: [], workouts: [], weight });
    expect(p.weigh_ins).toHaveLength(200);
    expect(p.weigh_ins.at(-1)!.measured_at).toBe(weight[249].startDate);
  });

  it('skips sleep with no sessions and malformed records', () => {
    const p = buildSyncPayload({
      heart: [{ date: 'bad', restingBpm: 50 }],
      sleep: [{ date: '2026-12-30', totalSleepHours: 7, mergedSessions: [] }],
      workouts: [{ uuid: 'x', startDate: '2026-12-30T07:00:00Z', durationSeconds: 0 }],
      weight: [{ value: 'heavy', startDate: '2026-12-30T07:00:00Z' }]
    });
    expect(p).toEqual({ days: [], workouts: [], weigh_ins: [] });
  });
});

describe('syncWindowStart', () => {
  const now = Date.parse('2026-12-31T12:00:00Z');
  const midnight = (ms: number) => {
    const d = new Date(ms);
    d.setHours(0, 0, 0, 0);
    return d.getTime();
  };
  it('reads whole local days: 14 the first time, then from two days before the last sync, at most 30', () => {
    expect(syncWindowStart(now, null).getTime()).toBe(midnight(now - 13 * DAY));
    expect(syncWindowStart(now, now - DAY).getTime()).toBe(midnight(now - 3 * DAY));
    expect(syncWindowStart(now, now - 90 * DAY).getTime()).toBe(midnight(now - 29 * DAY));
    expect(new Date(syncWindowStart(now, now - DAY)).getHours()).toBe(0);
  });
});

describe('HealthIntegration.syncRecentData', () => {
  it('reads each type, posts the payload and records the sync time', async () => {
    readSamplesMock.mockImplementation(async ({ dataType }: { dataType: string }) => ({
      samples: { heart: RAW.heart, sleep: RAW.sleep, workout: RAW.workouts, weight: RAW.weight }[dataType] ?? []
    }));
    apiPostMock.mockResolvedValue({ status: 'success', days: 1, workouts: 1, weigh_ins: 1 });
    const now = new Date('2026-12-31T12:00:00Z');
    const res = await HealthIntegration.syncRecentData(now);
    expect(res).toMatchObject({ days: 1, workouts: 1, weigh_ins: 1 });
    expect(readSamplesMock.mock.calls.map((c) => c[0].dataType).sort()).toEqual(['heart', 'sleep', 'weight', 'workout']);
    const start = new Date(now.getTime() - 13 * DAY);
    start.setHours(0, 0, 0, 0);
    expect(readSamplesMock.mock.calls[0][0].startDate).toBe(start.toISOString());
    const [path, payload] = apiPostMock.mock.calls[0];
    expect(path).toBe('/v1/healthkit/sync');
    expect(payload.days).toHaveLength(1);
    expect(payload.workouts[0].uuid).toBe('U-1');
    expect(localStorage.getItem(HEALTHKIT_LAST_SYNC_KEY)).toBe(String(now.getTime()));
    expect(saveSampleMock).not.toHaveBeenCalled(); // read only
  });

  it('sends what it could read when one type fails, but keeps the window for next time', async () => {
    readSamplesMock.mockImplementation(async ({ dataType }: { dataType: string }) => {
      if (dataType === 'heart') throw new Error('query failed');
      return { samples: dataType === 'weight' ? RAW.weight : [] };
    });
    apiPostMock.mockResolvedValue({});
    await HealthIntegration.syncRecentData(new Date('2026-12-31T12:00:00Z'));
    expect(apiPostMock.mock.calls[0][1].weigh_ins).toHaveLength(1);
    expect(localStorage.getItem(HEALTHKIT_LAST_SYNC_KEY)).toBeNull();
  });

  it('leaves the sync time on a failed post', async () => {
    readSamplesMock.mockResolvedValue({ samples: [] });
    apiPostMock.mockRejectedValue(new Error('offline'));
    await expect(HealthIntegration.syncRecentData()).rejects.toThrow('offline');
    expect(localStorage.getItem(HEALTHKIT_LAST_SYNC_KEY)).toBeNull();
  });

  it('does nothing off iOS', async () => {
    isNativePlatformMock.mockReturnValue(false);
    expect(await HealthIntegration.syncRecentData()).toBeNull();
    expect(readSamplesMock).not.toHaveBeenCalled();
    expect(apiPostMock).not.toHaveBeenCalled();
  });
});

describe('HealthIntegration.syncIfDue', () => {
  it('syncs only when linked, allowed on this iPhone and the last sync is over an hour old', async () => {
    readSamplesMock.mockResolvedValue({ samples: [] });
    apiPostMock.mockResolvedValue({});
    // Linked from another iPhone: this one never showed the explainer / permission sheet.
    await HealthIntegration.syncIfDue(true);
    expect(apiPostMock).not.toHaveBeenCalled();
    expect(requestAuthorizationMock).not.toHaveBeenCalled();
    localStorage.setItem(HEALTHKIT_DEVICE_KEY, '1');
    await HealthIntegration.syncIfDue(false);
    expect(apiPostMock).not.toHaveBeenCalled();
    localStorage.setItem(HEALTHKIT_LAST_SYNC_KEY, String(Date.now() - 10 * 60_000));
    await HealthIntegration.syncIfDue(true);
    expect(apiPostMock).not.toHaveBeenCalled();
    localStorage.setItem(HEALTHKIT_LAST_SYNC_KEY, String(Date.now() - 2 * 3_600_000));
    await HealthIntegration.syncIfDue(true);
    expect(apiPostMock).toHaveBeenCalledOnce();
  });

  it('never throws', async () => {
    localStorage.setItem(HEALTHKIT_DEVICE_KEY, '1');
    readSamplesMock.mockResolvedValue({ samples: [] });
    apiPostMock.mockRejectedValue(new Error('500'));
    await expect(HealthIntegration.syncIfDue(true)).resolves.toBeUndefined();
  });
});

describe('connectAppleHealth', () => {
  it('prompts iOS, records the link, then syncs', async () => {
    const order: string[] = [];
    requestAuthorizationMock.mockImplementation(async () => order.push('prompt'));
    readSamplesMock.mockResolvedValue({ samples: [] });
    apiPostMock.mockImplementation(async (path: string) => {
      order.push(path);
      return {};
    });
    await connectAppleHealth();
    expect(order).toEqual(['prompt', '/v1/healthkit/connect', '/v1/healthkit/sync']);
    expect(apiPostMock.mock.calls[0][1]).toEqual({ consent: true });
    expect(localStorage.getItem(HEALTHKIT_DEVICE_KEY)).toBe('1');
    HealthIntegration.forgetSync();
    expect(localStorage.getItem(HEALTHKIT_DEVICE_KEY)).toBeNull();
    expect(localStorage.getItem(HEALTHKIT_LAST_SYNC_KEY)).toBeNull();
  });

  it("doesn't link when the permission sheet failed", async () => {
    requestAuthorizationMock.mockRejectedValue(new Error('no'));
    await expect(connectAppleHealth()).rejects.toThrow(/permissions/);
    expect(apiPostMock).not.toHaveBeenCalled();
    expect(localStorage.getItem(HEALTHKIT_DEVICE_KEY)).toBeNull();
  });

  it('reports a failed first sync without undoing the link', async () => {
    requestAuthorizationMock.mockResolvedValue({});
    readSamplesMock.mockResolvedValue({ samples: [] });
    apiPostMock.mockImplementation(async (path: string) => {
      if (path === '/v1/healthkit/sync') throw new Error('Server busy');
      return {};
    });
    expect(await connectAppleHealth()).toEqual({ result: null, syncError: 'Server busy' });
  });
});
