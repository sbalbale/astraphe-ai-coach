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

  it('makes Apple Health connectable only in the iOS app, and WHOOP/Garmin everywhere', () => {
    expect(connectBadge('apple', false)).toBe('iPhone app');
    expect(connectBadge('apple', false, undefined, false)).toBe('iPhone app');
    expect(connectBadge('apple', false, undefined, true)).toBeNull();
    expect(connectBadge('whoop', false)).toBeNull();
    expect(connectBadge('garmin', false)).toBeNull();
  });

  it('lets a linked Apple Health unlink anywhere', () => {
    expect(connectBadge('apple', true)).toBeNull();
  });
});

describe('unlinkMessage', () => {
  it('says Strava data is deleted on unlink', () => {
    expect(unlinkMessage('strava', 'Strava')).toMatch(/deletes the activities/);
  });

  it('tells Apple Health users how to stop iOS sharing too', () => {
    expect(unlinkMessage('apple', 'Apple Health')).toMatch(/Health app/);
  });

  it('keeps the old copy for other providers', () => {
    expect(unlinkMessage('whoop', 'WHOOP')).toBe('Astraphe stops syncing from WHOOP. Data already imported stays.');
  });
});
