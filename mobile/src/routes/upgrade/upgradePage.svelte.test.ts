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
const appleApi = vi.hoisted(() => ({ getAppleStatus: vi.fn(), syncAppleTransactions: vi.fn() }));
vi.mock('$lib/api/billingApple', async (orig) => ({ ...(await orig<object>()), ...appleApi }));
const iap = vi.hoisted(() => ({
  PurchaseCancelled: class extends Error {},
  loadProducts: vi.fn(),
  purchase: vi.fn(),
  restore: vi.fn(),
  isUSStorefront: vi.fn(),
  currentEntitlements: vi.fn(),
  manageSubscriptions: vi.fn()
}));
vi.mock('$lib/iap/appleIap', () => iap);

import Page from './+page.svelte';

const OFF = { enabled: false, plans: [], founding: null, payer_ack_role: 'adult_or_guardian', payer_ack_text: '', trial_days: 0, subscription: null, terms_version: '', terms_url: '' };
const ON = {
  enabled: true,
  plans: [{ plan: 'monthly', amount_cents: 999, currency: 'usd', interval: 'month' }],
  founding: null,
  payer_ack_role: 'adult_or_guardian',
  payer_ack_text: "I'm 18 or older, or I'm the parent or guardian of this account holder and I agree to the Subscription Terms on their behalf.",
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

const APPLE_ON = {
  enabled: true,
  products: [{ plan: 'monthly', product_id: 'com.astraphe.premium.monthly' }],
  founding: null,
  app_account_token: 'u1',
  subscription: null,
  manage_url: 'https://apps.apple.com/account/subscriptions',
  terms_url: '',
  terms_version: '2026-12',
  web_subscribe_url: 'https://app.astrapheai.com/upgrade'
};

beforeEach(() => {
  native.mockReturnValue(false);
  appleApi.getAppleStatus.mockResolvedValue({ ...APPLE_ON, enabled: false, products: [] });
  iap.currentEntitlements.mockResolvedValue([]);
  iap.loadProducts.mockResolvedValue([
    { identifier: 'com.astraphe.premium.monthly', title: 'Premium', priceString: '$9.99', price: 9.99, currencyCode: 'USD' }
  ]);
  iap.isUSStorefront.mockResolvedValue(true);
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

  it('offers the App Store purchase in the iOS app when Apple IAP is on, and never calls it on the web', async () => {
    billingApi.getBillingStatus.mockResolvedValue(ON);
    appleApi.getAppleStatus.mockResolvedValue(APPLE_ON);
    const web = await render();
    expect(iap.currentEntitlements).not.toHaveBeenCalled();
    expect(web.querySelector('[data-testid="apple-subscribe"]')).toBeNull();
    mounted.forEach((m) => unmount(m));
    mounted = [];

    native.mockReturnValue(true);
    const el = await render();
    expect(el.querySelector('[data-testid="apple-subscribe"]')).not.toBeNull();
    expect(el.querySelector('[data-testid="web-subscribe"]')).toBeNull();
    expect(el.querySelector('form[aria-label="Request Premium"]')).toBeNull();
    expect(iap.currentEntitlements).toHaveBeenCalled();
    // US storefront: the web link says it's cheaper, with the web monthly price from Stripe.
    expect(el.querySelector('[data-testid="apple-web-link"] a')?.textContent?.trim()).toBe('Save on the web — from $9.99/month');
  });

  it('keeps Request Premium in the iOS app when Apple IAP is off', async () => {
    native.mockReturnValue(true);
    billingApi.getBillingStatus.mockResolvedValue(OFF);
    const el = await render();
    expect(el.querySelector('[data-testid="apple-subscribe"]')).toBeNull();
    expect(el.querySelector('form[aria-label="Request Premium"]')).not.toBeNull();
  });

  it('shows an App Store subscription with how to manage it at Apple', async () => {
    native.mockReturnValue(true);
    account.getUpgradeStatus.mockResolvedValue({ ...USED_TRIAL, tier: 'premium' });
    billingApi.getBillingStatus.mockResolvedValue(OFF);
    appleApi.getAppleStatus.mockResolvedValue({
      ...APPLE_ON,
      subscription: {
        provider: 'apple', status: 'active', plan: 'monthly', interval: 'month', amount_cents: 999,
        currency: 'usd', cancel_at_period_end: false, current_period_end: '2027-02-01T12:00:00Z', trial_end: null
      }
    });
    const el = await render();
    const card = el.querySelector('[data-testid="subscription-card"]')!;
    expect(card.textContent).toContain('Premium Monthly');
    expect(card.querySelector('[data-testid="apple-manage-note"]')?.textContent).toContain('Subscriptions');
    const manage = [...card.querySelectorAll('button')].find((b) => b.textContent?.includes('Manage in the App Store'))!;
    manage.click();
    expect(iap.manageSubscriptions).toHaveBeenCalled();
    expect(el.querySelector('[data-testid="apple-subscribe"]')).toBeNull();
  });

  it('shows an App Store subscription on the web too, with where to manage it', async () => {
    account.getUpgradeStatus.mockResolvedValue({ ...USED_TRIAL, tier: 'premium' });
    billingApi.getBillingStatus.mockResolvedValue(ON);
    appleApi.getAppleStatus.mockResolvedValue({
      ...APPLE_ON,
      subscription: {
        provider: 'apple', status: 'active', plan: 'annual', interval: 'year', amount_cents: 9999,
        currency: 'usd', cancel_at_period_end: false, current_period_end: '2027-12-01T12:00:00Z', trial_end: null
      }
    });
    const el = await render();
    const card = el.querySelector('[data-testid="subscription-card"]')!;
    expect(card.textContent).toContain('Premium Annual');
    expect(card.querySelector('[data-testid="apple-manage-note"] a')?.getAttribute('href')).toBe(APPLE_ON.manage_url);
    expect(iap.currentEntitlements).not.toHaveBeenCalled();
  });

  it('in Apple billing retry, explains how to fix payment instead of offering a new purchase', async () => {
    native.mockReturnValue(true);
    billingApi.getBillingStatus.mockResolvedValue(OFF);
    appleApi.getAppleStatus.mockResolvedValue({
      ...APPLE_ON,
      subscription: {
        provider: 'apple', status: 'billing_retry', plan: 'monthly', interval: 'month', amount_cents: 999,
        currency: 'usd', cancel_at_period_end: false, current_period_end: '2027-01-01T12:00:00Z', trial_end: null
      }
    });
    const el = await render();
    expect(el.querySelector('[data-testid="subscription-card"]')?.textContent).toContain("Apple couldn't renew it");
    expect(el.querySelector('[data-testid="apple-subscribe"]')).toBeNull();
  });
});
