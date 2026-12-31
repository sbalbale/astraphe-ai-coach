import { afterEach, describe, expect, it, vi } from 'vitest';
import { flushSync, mount, unmount } from 'svelte';
import WebSubscribe from './WebSubscribe.svelte';
import { LEGAL_URLS } from '$lib/legalLinks';
import type { BillingStatus } from '$lib/api/billing';

const STATUS: BillingStatus = {
  enabled: true,
  plans: [
    { plan: 'monthly', amount_cents: 999, currency: 'usd', interval: 'month' },
    { plan: 'annual', amount_cents: 9900, currency: 'usd', interval: 'year' }
  ],
  trial_days: 0,
  subscription: null,
  terms_version: '2026-12',
  terms_url: 'https://astrapheai.com/subscription-terms'
};

let mounted: ReturnType<typeof mount>[] = [];

function render(props: Record<string, unknown>) {
  const target = document.createElement('div');
  document.body.appendChild(target);
  mounted.push(mount(WebSubscribe, { target, props: props as never }));
  flushSync();
  return target;
}

async function settle() {
  for (let i = 0; i < 5; i++) {
    await Promise.resolve();
    flushSync();
  }
}

afterEach(() => {
  mounted.forEach((m) => unmount(m));
  mounted = [];
  document.body.innerHTML = '';
});

describe('WebSubscribe', () => {
  it('shows the renewal terms next to a button that needs the unticked consent box', () => {
    const el = render({ status: STATUS, checkout: vi.fn(), navigate: vi.fn() });
    const terms = el.querySelector('[data-testid="renewal-terms"]')?.textContent ?? '';
    expect(terms).toContain('$9.99/month');
    expect(terms).toContain('renews automatically every month until you cancel');
    expect(terms).toContain('Manage subscription');
    const box = el.querySelector<HTMLInputElement>('[data-testid="renewal-consent"]')!;
    expect(box.checked).toBe(false);
    const button = el.querySelector<HTMLButtonElement>('button[type="submit"]')!;
    expect(button.disabled).toBe(true);
    expect(button.textContent).toContain('Subscribe · $9.99/month');
    expect([...el.querySelectorAll('a')].some((a) => a.getAttribute('href') === LEGAL_URLS.subscription)).toBe(true);
  });

  it('starts checkout with consent and goes to Stripe', async () => {
    const checkout = vi.fn().mockResolvedValue('https://checkout.stripe.com/c/pay/cs_1');
    const navigate = vi.fn();
    const el = render({ status: STATUS, checkout, navigate });
    const box = el.querySelector<HTMLInputElement>('[data-testid="renewal-consent"]')!;
    box.click();
    flushSync();
    const button = el.querySelector<HTMLButtonElement>('button[type="submit"]')!;
    expect(button.disabled).toBe(false);
    button.click();
    await settle();
    expect(checkout).toHaveBeenCalledWith('monthly', true, '2026-12');
    expect(navigate).toHaveBeenCalledWith('https://checkout.stripe.com/c/pay/cs_1');
  });

  it('switching plan clears consent and updates the terms', () => {
    const el = render({ status: STATUS, checkout: vi.fn(), navigate: vi.fn() });
    el.querySelector<HTMLInputElement>('[data-testid="renewal-consent"]')!.click();
    flushSync();
    el.querySelector<HTMLInputElement>('input[value="annual"]')!.click();
    flushSync();
    expect(el.querySelector<HTMLInputElement>('[data-testid="renewal-consent"]')!.checked).toBe(false);
    expect(el.querySelector('[data-testid="renewal-terms"]')?.textContent).toContain('every year');
  });

  it('shows the trial conversion terms and a trial button', () => {
    const el = render({ status: { ...STATUS, trial_days: 7 }, checkout: vi.fn(), navigate: vi.fn() });
    expect(el.querySelector('[data-testid="renewal-terms"]')?.textContent).toContain('Free for 7 days. Unless you cancel before');
    expect(el.querySelector('button[type="submit"]')?.textContent).toContain('Start 7-day free trial');
  });

  it('shows the error when checkout fails', async () => {
    const checkout = vi.fn().mockRejectedValue(new Error('Billing is down'));
    const el = render({ status: STATUS, checkout, navigate: vi.fn() });
    el.querySelector<HTMLInputElement>('[data-testid="renewal-consent"]')!.click();
    flushSync();
    el.querySelector<HTMLButtonElement>('button[type="submit"]')!.click();
    await settle();
    expect(el.textContent).toContain("Couldn't start checkout. Try again.");
  });
});
