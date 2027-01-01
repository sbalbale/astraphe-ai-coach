import { describe, expect, it } from 'vitest';
import { connectBadge, unlinkDeletedData, unlinkMessage } from './connectionAvailability';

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
    expect(unlinkMessage('apple', 'Apple Health')).toMatch(/deletes the workouts/);
  });

  it('says WHOOP data is deleted on unlink (WHOOP terms §4.2(b))', () => {
    expect(unlinkMessage('whoop', 'WHOOP')).toMatch(/deletes the workouts, sleep, recovery and heart-rate data/);
  });

  it('says Intervals.icu data is deleted on unlink', () => {
    expect(unlinkMessage('intervals_icu', 'Intervals.icu')).toMatch(/deletes the activities, streams and wellness data/);
  });

  it('keeps the old copy for other providers', () => {
    expect(unlinkMessage('garmin', 'Garmin')).toBe('Astraphe AI stops syncing from Garmin. Data already imported stays.');
  });
});

describe('unlinkDeletedData', () => {
  it('is true for providers whose unlink purges', () => {
    for (const p of ['strava', 'whoop', 'intervals_icu', 'healthkit']) expect(unlinkDeletedData(p, { status: 'success' } as never)).toBe(true);
  });
  it('follows Garmin\'s purged flag', () => {
    expect(unlinkDeletedData('garmin', { purged: true })).toBe(true);
    expect(unlinkDeletedData('garmin', { purged: false })).toBe(false);
    expect(unlinkDeletedData('garmin', null)).toBe(false);
  });
});
