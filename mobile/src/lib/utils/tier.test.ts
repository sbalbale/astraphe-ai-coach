import { describe, expect, it } from 'vitest';
import { effectiveTier, hasPremiumAccess, trialEndsAtMs } from './tier';

const NOW = Date.parse('2026-11-20T00:00:00Z');

describe('effectiveTier', () => {
  it('keeps an active trial', () => {
    expect(effectiveTier({ tier: 'trial', trial_ends_at: '2026-11-25T00:00:00Z' }, null, NOW)).toBe('trial');
  });
  it('drops an expired trial to free', () => {
    expect(effectiveTier({ tier: 'trial', trial_ends_at: '2026-11-19T00:00:00Z' }, null, NOW)).toBe('free');
  });
  it('falls back to signup + 14 days', () => {
    expect(effectiveTier({ tier: 'trial' }, '2026-11-01T00:00:00Z', NOW)).toBe('free');
    expect(effectiveTier({ tier: 'trial' }, '2026-11-10T00:00:00Z', NOW)).toBe('trial');
    expect(trialEndsAtMs({}, '2026-11-01T00:00:00Z')).toBe(Date.parse('2026-11-15T00:00:00Z'));
  });
  it('leaves premium and free alone; unknown is free', () => {
    expect(effectiveTier({ tier: 'premium', trial_ends_at: '2000-01-01T00:00:00Z' }, null, NOW)).toBe('premium');
    expect(effectiveTier({ tier: 'gold' }, null, NOW)).toBe('free');
  });
});

describe('hasPremiumAccess', () => {
  it('opens premium features to premium and an active trial', () => {
    expect(hasPremiumAccess('premium')).toBe(true);
    expect(hasPremiumAccess('trial')).toBe(true);
    expect(hasPremiumAccess('free')).toBe(false);
  });
});

import { isTrialEligible, tierDisplayLabel, trialDaysLeft, upgradeAction } from './tier';

describe('trialDaysLeft / tierDisplayLabel', () => {
  it('rounds up and never goes negative', () => {
    expect(trialDaysLeft(NOW + 1.2 * 86_400_000, NOW)).toBe(2);
    expect(trialDaysLeft(NOW - 5000, NOW)).toBe(0);
    expect(trialDaysLeft(null, NOW)).toBeNull();
  });
  it('labels each tier', () => {
    expect(tierDisplayLabel('premium', null, NOW)).toBe('Premium');
    expect(tierDisplayLabel('free', null, NOW)).toBe('Free');
    expect(tierDisplayLabel('trial', NOW + 9 * 86_400_000, NOW)).toBe('Trial · 9d left');
    expect(tierDisplayLabel('trial', null, NOW)).toBe('Trial');
  });
});

describe('isTrialEligible', () => {
  it('allows a free account with no trial history', () => {
    expect(isTrialEligible({}, 'free')).toBe(true);
    expect(isTrialEligible(undefined, 'free')).toBe(true);
  });
  it('counts the signup trial and expired trials as used', () => {
    expect(isTrialEligible({ trial_used: true }, 'free')).toBe(false);
    expect(isTrialEligible({ tier: 'trial', trial_ends_at: '2026-01-01T00:00:00Z' }, 'free')).toBe(false);
    expect(isTrialEligible({ tier: 'free', trial_ends_at: '2026-01-01T00:00:00Z' }, 'free')).toBe(false);
  });
  it('is never offered to trial or premium accounts', () => {
    expect(isTrialEligible({}, 'trial')).toBe(false);
    expect(isTrialEligible({}, 'premium')).toBe(false);
  });
});

describe('upgradeAction', () => {
  const base = { tier: 'free' as const, trial_eligible: false, premium_request: null };
  it('offers nothing to premium or an active trial', () => {
    expect(upgradeAction({ ...base, tier: 'premium' })).toBe('none');
    expect(upgradeAction({ ...base, tier: 'trial', trial_eligible: true })).toBe('none');
  });
  it('offers the trial first, then a request', () => {
    expect(upgradeAction({ ...base, trial_eligible: true })).toBe('start-trial');
    expect(upgradeAction(base)).toBe('request');
  });
  it('shows a pending request, and lets a declined one ask again', () => {
    expect(upgradeAction({ ...base, premium_request: { status: 'pending' } })).toBe('requested');
    expect(upgradeAction({ ...base, premium_request: { status: 'declined' } })).toBe('request');
  });
});
