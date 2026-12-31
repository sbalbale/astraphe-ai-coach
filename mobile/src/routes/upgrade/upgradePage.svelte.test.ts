import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { flushSync, mount, unmount } from 'svelte';

const native = vi.hoisted(() => vi.fn(() => false));
vi.mock('@capacitor/core', () => ({ Capacitor: { isNativePlatform: () => native() } }));
const goto = vi.hoisted(() => vi.fn().mockResolvedValue(undefined));
vi.mock('$app/navigation', () => ({ goto }));
vi.mock('$lib/stores/authStore.svelte', () => ({
  authStore: { tier: 'free', trialEndsAt: null, refreshUser: vi.fn().mockResolvedValue(undefined) }
}));
vi.mock('$lib/components/SubpageHeader.svelte', async () => ({
  default: (await import('$lib/components/ui/Spinner.svelte')).default
}));
const account = vi.hoisted(() => ({
  getUpgradeStatus: vi.fn(),
  requestPremium: vi.fn(),
  startTrial: vi.fn(),
  PREMIUM_NOTE_MAX: 500
}));
vi.mock('$lib/api/account', () => account);
const billingApi = vi.hoisted(() => ({ getBillingStatus: vi.fn(), openBillingPortal: vi.fn(), startCheckout: vi.fn() }));
vi.mock('$lib/api/billing', async (orig) => ({ ...(await orig<object>()), ...billingApi }));

import Page from './+page.svelte';

const OFF = { enabled: false, plans: [], trial_days: 0, subscription: null, terms_version: '', terms_url: '' };
const ON = {
  enabled: true,
  plans: [{ plan: 'monthly', amount_cents: 999, currency: 'usd', interval: 'month' }],
  trial_days: 0,
  subscription: null,
  terms_version: '2026-12',
  terms_url: ''
};
const USED_TRIAL = { tier: 'free', trial_ends_at: null, trial_eligible: false, premium_request: null };

let mounted: ReturnType<typeof mount>[] = [];

async function render() {
  const target = document.createElement('div');
  document.body.appendChild(target);
  mounted.push(mount(Page, { target }));
  for (let i = 0; i < 8; i++) {
    await Promise.resolve();
    flushSync();
  }
  return target;
}

beforeEach(() => {
  native.mockReturnValue(false);
  account.getUpgradeStatus.mockResolvedValue(USED_TRIAL);
});

afterEach(() => {
  mounted.forEach((m) => unmount(m));
  mounted = [];
  document.body.innerHTML = '';
  vi.clearAllMocks();
});

describe('/upgrade with and without web billing', () => {
  it('keeps the Request Premium flow when billing is off', async () => {
    billingApi.getBillingStatus.mockResolvedValue(OFF);
    const el = await render();
    expect(el.querySelector('form[aria-label="Request Premium"]')).not.toBeNull();
    expect(el.querySelector('[data-testid="web-subscribe"]')).toBeNull();
  });

  it('keeps the Request Premium flow when the billing status call fails', async () => {
    billingApi.getBillingStatus.mockRejectedValue(new Error('404'));
    const el = await render();
    expect(el.querySelector('form[aria-label="Request Premium"]')).not.toBeNull();
  });

  it('offers the web subscription when billing is on', async () => {
    billingApi.getBillingStatus.mockResolvedValue(ON);
    const el = await render();
    expect(el.querySelector('[data-testid="web-subscribe"]')).not.toBeNull();
    expect(el.querySelector('form[aria-label="Request Premium"]')).toBeNull();
  });

  it('never offers Stripe checkout in the native app', async () => {
    native.mockReturnValue(true);
    billingApi.getBillingStatus.mockResolvedValue(ON);
    const el = await render();
    expect(el.querySelector('[data-testid="web-subscribe"]')).toBeNull();
  });

  it('shows the subscription with Manage subscription once subscribed', async () => {
    account.getUpgradeStatus.mockResolvedValue({ ...USED_TRIAL, tier: 'premium' });
    billingApi.getBillingStatus.mockResolvedValue({
      ...ON,
      subscription: {
        provider: 'stripe', status: 'active', plan: 'monthly', interval: 'month', amount_cents: 999,
        currency: 'usd', cancel_at_period_end: false, current_period_end: '2027-02-01T12:00:00Z', trial_end: null
      }
    });
    const el = await render();
    const card = el.querySelector('[data-testid="subscription-card"]')!;
    expect(card.textContent).toContain('Premium Monthly · $9.99/month plus tax');
    expect(card.textContent).toContain('Renews automatically on February 1, 2027');
    expect([...card.querySelectorAll('button')].some((b) => b.textContent?.includes('Manage subscription'))).toBe(true);
    expect(el.querySelector('[data-testid="web-subscribe"]')).toBeNull();
  });

  it('after Stripe Checkout, confirms and refreshes the session', async () => {
    window.history.pushState({}, '', '/upgrade?checkout=success');
    billingApi.getBillingStatus.mockResolvedValue(ON);
    const { authStore } = await import('$lib/stores/authStore.svelte');
    const el = await render();
    expect(el.textContent).toContain('Thanks for subscribing');
    expect(authStore.refreshUser).toHaveBeenCalledWith({ token: true });
    expect(goto).toHaveBeenCalledWith('/upgrade', expect.objectContaining({ replaceState: true }));
    window.history.pushState({}, '', '/');
  });
});
