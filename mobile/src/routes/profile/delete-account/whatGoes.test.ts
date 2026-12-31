import { describe, expect, it } from 'vitest';
import { WHAT_GOES } from './whatGoes';

describe('delete account: what goes', () => {
  it('says connected apps are disconnected, not that access is revoked', () => {
    const apps = WHAT_GOES.find((line) => line.startsWith('Connected apps'));
    expect(apps).toBeDefined();
    expect(apps).toMatch(/we disconnect Garmin, WHOOP, Strava and Intervals\.icu/);
    expect(apps).toMatch(/delete the data they sent us/);
    // An unofficial Garmin session or an Intervals.icu key has nothing to revoke.
    expect(WHAT_GOES.join(' ')).not.toMatch(/revoked/i);
  });

  it('mentions the mailing list and uploaded files', () => {
    const all = WHAT_GOES.join(' ');
    expect(all).toMatch(/mailing-list subscription/);
    expect(all).toMatch(/files you uploaded to the coach/);
  });
});
