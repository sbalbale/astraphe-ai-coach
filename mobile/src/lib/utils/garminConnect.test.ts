import { describe, expect, it } from 'vitest';
import {
  GARMIN_AI_STATEMENT,
  GARMIN_COACH_NOTE,
  GARMIN_DERIVED_LABEL,
  GARMIN_UNOFFICIAL_WARNING,
  biometricFromGarmin,
  garminAttributionLabel,
  garminConnectMode,
  garminPermissionLabels,
  hasGarminLink,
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
  });
  it('names Garmin as a contributing source in the coach note', () => {
    expect(GARMIN_COACH_NOTE).toBe('uses Garmin data');
    expect(GARMIN_DERIVED_LABEL).toBe('Derived in part from Garmin data');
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
