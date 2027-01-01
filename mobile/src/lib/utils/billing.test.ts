import { describe, expect, it } from 'vitest';
import { consentLabel, formatMoney, renewalTerms, shortPrice, trialEndDate } from './billing';

const monthly = { plan: 'monthly' as const, amount_cents: 999, currency: 'usd', interval: 'month' as const };
const annual = { plan: 'annual' as const, amount_cents: 7999, currency: 'usd', interval: 'year' as const };
const NOW = new Date('2027-01-10T12:00:00Z');

describe('billing disclosures', () => {
  it('formats prices', () => {
    expect(formatMoney(999)).toBe('$9.99');
    expect(formatMoney(129900)).toBe('$1,299.00');
    expect(shortPrice(annual)).toBe('$79.99/year');
  });

  it('states price, frequency, automatic renewal and how to cancel', () => {
    const text = renewalTerms(monthly, 0, NOW).join(' ');
    expect(text).toContain("You'll be charged $9.99 plus applicable tax today, then every month.");
    expect(text).toContain('renews automatically every month until you cancel');
    expect(text).toContain('Profile → Subscription → Manage subscription');
    expect(text).toContain('Subscription Terms');
  });

  it('gives the trial conversion date and amount', () => {
    expect(trialEndDate(7, NOW)?.toISOString()).toBe('2027-01-17T12:00:00.000Z');
    const first = renewalTerms(annual, 7, NOW)[0];
    expect(first).toContain('Free for 7 days');
    expect(first).toContain("you'll be charged $79.99 plus applicable tax on January 17, 2027, then every year");
  });

  it('consent label names the price and period', () => {
    expect(consentLabel(monthly, 0)).toContain("I'll be charged $9.99 plus tax every month until I cancel");
    expect(consentLabel(monthly, 7)).toContain('after the 7-day free trial every month');
  });
});
