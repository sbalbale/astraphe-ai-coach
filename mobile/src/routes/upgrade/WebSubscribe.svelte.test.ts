import { afterEach, describe, expect, it, vi } from 'vitest';
import { flushSync, mount, unmount } from 'svelte';
import WebSubscribe from './WebSubscribe.svelte';
import { LEGAL_URLS } from '$lib/legalLinks';
import { PAYER_ACK_TEXT, type BillingStatus } from '$lib/api/billing';

const STATUS: BillingStatus = {
  enabled: true,
  plans: [
    { plan: 'monthly', amount_cents: 999, currency: 'usd', interval: 'month' },
    { plan: 'annual', amount_cents: 7999, currency: 'usd', interval: 'year' }
  ],
  founding: null,
  payer_ack_role: 'adult_or_guardian',
  payer_ack_text: PAYER_ACK_TEXT.adult_or_guardian,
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
    expect(button.disabled).toBe(true); // the payer acknowledgment is required too
    el.querySelector<HTMLInputElement>('[data-testid="payer-ack"]')!.click();
    flushSync();
    expect(button.disabled).toBe(false);
    button.click();
    await settle();
    expect(checkout).toHaveBeenCalledWith('monthly', true, '2026-12', true);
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
    el.querySelector<HTMLInputElement>('[data-testid="payer-ack"]')!.click();
    flushSync();
    el.querySelector<HTMLButtonElement>('button[type="submit"]')!.click();
    await settle();
    expect(el.textContent).toContain("Couldn't start checkout. Try again.");
  });

  it('shows the adult-or-guardian payer wording, or the guardian wording for a minor account', () => {
    let el = render({ status: STATUS, checkout: vi.fn(), navigate: vi.fn() });
    const label = () => el.querySelector('[data-testid="payer-ack"]')!.closest('label')!.textContent ?? '';
    expect(label()).toContain("I'm 18 or older, or I'm the parent or guardian of this account holder");
    expect(el.querySelector<HTMLInputElement>('[data-testid="payer-ack"]')!.checked).toBe(false);
    el = render({
      status: { ...STATUS, payer_ack_role: 'guardian', payer_ack_text: PAYER_ACK_TEXT.guardian },
      checkout: vi.fn(),
      navigate: vi.fn()
    });
    expect(label()).toContain("I'm the parent or guardian of this account holder and I agree to the Subscription Terms");
    expect(label()).not.toContain('18 or older');
  });

  it('offers the founding plan with its spots left, priced from the server', async () => {
    const checkout = vi.fn().mockResolvedValue('https://checkout.stripe.com/c/pay/cs_2');
    const status: BillingStatus = {
      ...STATUS,
      plans: [...STATUS.plans, { plan: 'founding', amount_cents: 5999, currency: 'usd', interval: 'year' }],
      founding: { limit: 100, spots_left: 37 }
    };
    const el = render({ status, checkout, navigate: vi.fn() });
    const note = el.querySelector('[data-testid="founding-note"]')?.textContent ?? '';
    expect(note).toContain('Locked in while you stay subscribed');
    expect(note).toContain('37 spots left');
    const option = el.querySelector<HTMLInputElement>('input[value="founding"]')!;
    expect(option.closest('label')!.textContent).toContain('Founding member');
    expect(option.closest('label')!.textContent).toContain('$59.99/year');
    option.click();
    flushSync();
    expect(el.querySelector('[data-testid="renewal-terms"]')?.textContent).toContain('locked in for as long as this subscription stays active');
    el.querySelector<HTMLInputElement>('[data-testid="renewal-consent"]')!.click();
    el.querySelector<HTMLInputElement>('[data-testid="payer-ack"]')!.click();
    flushSync();
    el.querySelector<HTMLButtonElement>('button[type="submit"]')!.click();
    await settle();
    expect(checkout).toHaveBeenCalledWith('founding', true, '2026-12', true);
  });

  it('has no founding option when the server offers none', () => {
    const el = render({ status: STATUS, checkout: vi.fn(), navigate: vi.fn() });
    expect(el.querySelector('input[value="founding"]')).toBeNull();
    expect(el.querySelector('[data-testid="founding-note"]')).toBeNull();
  });
});
