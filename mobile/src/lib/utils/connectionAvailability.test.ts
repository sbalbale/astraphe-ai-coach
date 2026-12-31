import { describe, expect, it } from 'vitest';
import { connectBadge, unlinkMessage } from './connectionAvailability';

describe('connectBadge', () => {
  it('shows Strava as not available while unlinked', () => {
    expect(connectBadge('strava', false)).toBe('Not available');
  });

  it('follows the backend flag for Strava', () => {
    expect(connectBadge('strava', false, false)).toBe('Not available');
    expect(connectBadge('strava', false, true)).toBeNull();
  });

  it('lets an already linked Strava account unlink', () => {
    expect(connectBadge('strava', true)).toBeNull();
  });

  it('keeps Apple Health as coming soon and WHOOP/Garmin connectable', () => {
    expect(connectBadge('apple', false)).toBe('Soon');
    expect(connectBadge('whoop', false)).toBeNull();
    expect(connectBadge('garmin', false)).toBeNull();
  });
});

describe('unlinkMessage', () => {
  it('says Strava data is deleted on unlink', () => {
    expect(unlinkMessage('strava', 'Strava')).toMatch(/deletes the activities/);
  });

  it('keeps the old copy for other providers', () => {
    expect(unlinkMessage('whoop', 'WHOOP')).toBe('Astraphe stops syncing from WHOOP. Data already imported stays.');
  });
});
