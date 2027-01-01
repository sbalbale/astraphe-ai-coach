import { describe, expect, it } from 'vitest';
import {
  GARMIN_AI_STATEMENT,
  GARMIN_COACH_NOTE,
  GARMIN_DATA_USED,
  GARMIN_DERIVED_LABEL,
  GARMIN_DISCONNECT_NOTE,
  GARMIN_UNOFFICIAL_WARNING,
  biometricFromGarmin,
  garminAttributionLabel,
  garminConnectMode,
  garminNeedsReconnect,
  garminPermissionLabels,
  garminUnlinkMessage,
  garminUnlinkResult,
  hasGarminLink,
  lastPushLabel,
  normalizeDeviceName,
  sleepFromGarmin,
  workoutFromGarmin,
  workoutGarminLabel,
  type GarminConnectionInfo
} from './garminConnect';
import { LEGAL_URLS } from '$lib/legalLinks';

const base: GarminConnectionInfo = {
  official_available: true,
  credential_login_enabled: false,
  connected: false,
  auth_method: null,
  permissions: [],
  device_model: null
};

describe('garminConnectMode', () => {
  it('uses the official flow by default', () => {
    expect(garminConnectMode(base)).toBe('official');
  });
  it('never offers the password login unless the server enables it', () => {
    expect(garminConnectMode({ ...base, official_available: false })).toBe('unavailable');
    expect(garminConnectMode({ ...base, official_available: false, credential_login_enabled: true })).toBe(
      'credential'
    );
    expect(garminConnectMode({ ...base, credential_login_enabled: true })).toBe('choice');
  });
  it('is unavailable without server info', () => {
    expect(garminConnectMode(null)).toBe('unavailable');
  });
});

describe('garminAttributionLabel', () => {
  it('shows Garmin plus the device model', () => {
    expect(garminAttributionLabel('Forerunner 965')).toBe('Garmin Forerunner 965');
    expect(garminAttributionLabel('Garmin fenix 8')).toBe('Garmin fenix 8');
  });
  it('falls back to Garmin', () => {
    expect(garminAttributionLabel(null)).toBe('Garmin');
    expect(garminAttributionLabel('  ')).toBe('Garmin');
  });
  it('treats "unknown" as no device', () => {
    expect(garminAttributionLabel('unknown')).toBe('Garmin');
    expect(garminAttributionLabel(' Unknown ')).toBe('Garmin');
    expect(normalizeDeviceName('UNKNOWN')).toBeNull();
    expect(normalizeDeviceName(undefined)).toBeNull();
    expect(normalizeDeviceName(' Edge 1050 ')).toBe('Edge 1050');
  });
});

describe('workout attribution', () => {
  it('labels Garmin workouts with the device name', () => {
    expect(workoutGarminLabel({ source: 'garmin', device_name: 'Forerunner 965' })).toBe('Garmin Forerunner 965');
    expect(workoutGarminLabel({ source: 'garmin', device_name: null })).toBe('Garmin');
    expect(workoutGarminLabel({ source: 'garmin', device_name: 'unknown' })).toBe('Garmin');
  });
  it('counts a workout merged from Garmin', () => {
    expect(workoutFromGarmin({ primary_source: 'garmin', source: 'strava' })).toBe(true);
    expect(workoutFromGarmin({ source: 'strava', source_ids: { strava: ['1'], garmin: '2' } })).toBe(true);
  });
  it('leaves other sources alone', () => {
    expect(workoutGarminLabel({ source: 'whoop', device_name: 'Forerunner 965' })).toBeNull();
    expect(workoutGarminLabel({ source: 'file_import' })).toBeNull();
    expect(workoutGarminLabel(null)).toBeNull();
  });
});

describe('biometric attribution', () => {
  const row = { metric_sources: { hrv_rmssd: 'whoop', resting_hr: 'garmin', sleep_duration_min: 'whoop' } };
  it('finds Garmin fields', () => {
    expect(biometricFromGarmin(row)).toBe(true);
    expect(biometricFromGarmin(row, ['resting_hr'])).toBe(true);
    expect(biometricFromGarmin(row, ['hrv_rmssd'])).toBe(false);
    expect(biometricFromGarmin({ hrv_source: 'garmin' }, ['hrv_rmssd'])).toBe(true);
    expect(biometricFromGarmin({ metric_sources: { hrv_rmssd: 'whoop' } })).toBe(false);
    expect(biometricFromGarmin(null)).toBe(false);
  });
  it('reads sleep from sleep fields or periods', () => {
    expect(sleepFromGarmin(row)).toBe(false);
    expect(sleepFromGarmin({ metric_sources: { sleep_score: 'garmin' } })).toBe(true);
    expect(sleepFromGarmin({ periods: [{ source: 'garmin' }] })).toBe(true);
    expect(sleepFromGarmin({ metric_sources: { resting_hr: 'garmin' } })).toBe(false);
  });
});

describe('Garmin link state', () => {
  it('a link waiting to be reconnected still counts as Garmin data', () => {
    expect(hasGarminLink({ integrations: { garmin: { connected: true } } })).toBe(true);
    expect(hasGarminLink({ integrations: { garmin: { connected: false, needs_reconnect: true } } })).toBe(true);
    expect(hasGarminLink({ integrations: { whoop: { connected: true } } })).toBe(false);
    expect(hasGarminLink(null)).toBe(false);
    expect(garminNeedsReconnect({ integrations: { garmin: { connected: false, needs_reconnect: true } } })).toBe(true);
    expect(garminNeedsReconnect({ integrations: { garmin: { connected: true } } })).toBe(false);
  });
  it('names Garmin as a contributing source in the coach note', () => {
    expect(GARMIN_COACH_NOTE).toBe('uses Garmin data');
    expect(GARMIN_DERIVED_LABEL).toBe('via Garmin');
  });
});

describe('lastPushLabel', () => {
  const now = Date.parse('2027-01-01T12:00:00Z');
  it('says when Garmin last sent data', () => {
    expect(lastPushLabel('2027-01-01T11:59:50Z', now)).toBe('Last data from Garmin: just now');
    expect(lastPushLabel('2027-01-01T11:55:00Z', now)).toBe('Last data from Garmin: 5 min ago');
    expect(lastPushLabel('2027-01-01T11:00:00Z', now)).toBe('Last data from Garmin: 1 hour ago');
    expect(lastPushLabel('2027-01-01T07:00:00Z', now)).toBe('Last data from Garmin: 5 hours ago');
    expect(lastPushLabel('2026-12-29T12:00:00Z', now)).toBe('Last data from Garmin: 3 days ago');
  });
  it('is null before the first push or for a bad date', () => {
    expect(lastPushLabel(null, now)).toBeNull();
    expect(lastPushLabel('not a date', now)).toBeNull();
  });
});

describe('unlink copy', () => {
  it('says what is deleted and what stays, without the password login when it is off', () => {
    const off = garminUnlinkMessage(false);
    expect(off).toMatch(/deletes the data it received through the official Garmin connection/);
    expect(off).toMatch(/stays/);
    expect(off).not.toMatch(/password/i);
    expect(garminUnlinkMessage(true)).toMatch(/imported earlier with the Garmin password login stay/);
  });
  it('reports kept history after the unlink', () => {
    expect(garminUnlinkResult({ purged: true, kept_history: false }, false)).toBe('Garmin disconnected and its data deleted.');
    const kept = garminUnlinkResult({ purged: true, kept_history: true }, false);
    expect(kept).toMatch(/was kept/);
    expect(kept).not.toMatch(/password/i);
    expect(garminUnlinkResult({ purged: true, kept_history: true }, true)).toMatch(/password login were kept/);
    expect(garminUnlinkResult(null, false)).toBe('Garmin disconnected and its data deleted.');
  });
});

describe('consent copy', () => {
  it('states that the self-hosted AI coach processes the data', () => {
    expect(GARMIN_AI_STATEMENT).toMatch(/AI coach/);
    expect(GARMIN_AI_STATEMENT).toMatch(/self-hosted/);
    expect(GARMIN_AI_STATEMENT).toMatch(/not medical advice/);
  });
  it('warns that the password login is unofficial', () => {
    expect(GARMIN_UNOFFICIAL_WARNING).toMatch(/not\s+affiliated with or endorsed by Garmin/);
    expect(GARMIN_UNOFFICIAL_WARNING).toMatch(/may violate Garmin's\s+terms/);
  });
  it('lists the data Garmin can send', () => {
    const text = GARMIN_DATA_USED.join(' ');
    for (const word of [/GPS/, /location/, /All-day heart rate/, /SpO2/, /pulse ox/, /respiration/, /skin temperature/, /VO2 max/, /Body composition/]) {
      expect(text).toMatch(word);
    }
  });
  it('says disconnecting deletes what came through this connection', () => {
    expect(GARMIN_DISCONNECT_NOTE).toMatch(/deletes the data Astraphe AI received through this Garmin connection/);
  });
  it('never mentions the password login outside the unofficial warning', () => {
    for (const text of [...GARMIN_DATA_USED, GARMIN_AI_STATEMENT, GARMIN_DISCONNECT_NOTE]) {
      expect(text).not.toMatch(/password|credential/i);
    }
  });
  it('links the AI transparency page', () => {
    expect(LEGAL_URLS.aiTransparency).toBe('https://astrapheai.com/ai');
  });
});

describe('garminPermissionLabels', () => {
  it('names known permissions and keeps unknown ones', () => {
    expect(garminPermissionLabels(['ACTIVITY_EXPORT', 'HEALTH_EXPORT', 'NEW_THING'])).toEqual([
      'Activities',
      'Health',
      'NEW_THING'
    ]);
  });
});
