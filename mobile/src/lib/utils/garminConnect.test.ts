import { describe, expect, it } from 'vitest';
import {
  GARMIN_AI_STATEMENT,
  GARMIN_UNOFFICIAL_WARNING,
  garminAttributionLabel,
  garminConnectMode,
  garminPermissionLabels,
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
