import { afterEach, describe, expect, it, vi } from 'vitest';
import { flushSync, mount, unmount } from 'svelte';

const { PurchaseCancelled } = vi.hoisted(() => ({ PurchaseCancelled: class PurchaseCancelled extends Error {} }));
vi.mock('$lib/iap/appleIap', () => ({ PurchaseCancelled }));

import AppleSubscribe from './AppleSubscribe.svelte';
import { LEGAL_URLS } from '$lib/legalLinks';
import type { AppleStatus } from '$lib/api/billingApple';

const STATUS: AppleStatus = {
  enabled: true,
  products: [
    { plan: 'monthly', product_id: 'p.monthly' },
    { plan: 'annual', product_id: 'p.annual' }
  ],
  founding: null,
  app_account_token: '11111111-2222-4333-8444-555555555555',
  subscription: null,
  manage_url: 'https://apps.apple.com/account/subscriptions',
  terms_url: '',
  terms_version: '2026-12',
  web_subscribe_url: 'https://app.astrapheai.com/upgrade'
};

const PRODUCTS = [
  { identifier: 'p.monthly', title: 'Premium', priceString: '$10.99', price: 10.99, currencyCode: 'USD' },
  { identifier: 'p.annual', title: 'Premium', priceString: '$89.99', price: 89.99, currencyCode: 'USD' }
];

function store(over: Record<string, unknown> = {}) {
  return {
    loadProducts: vi.fn().mockResolvedValue(PRODUCTS),
    isUSStorefront: vi.fn().mockResolvedValue(true),
    purchase: vi.fn().mockResolvedValue('signed.jws.value'),
    restore: vi.fn().mockResolvedValue([]),
    ...over
  };
}

const SYNCED = { linked: 1, ignored: 0, conflicts: 0, subscription: null, tier: 'premium' };

let mounted: ReturnType<typeof mount>[] = [];

async function render(props: Record<string, unknown>) {
  const target = document.createElement('div');
  document.body.appendChild(target);
  mounted.push(mount(AppleSubscribe, { target, props: props as never }));
  for (let i = 0; i < 8; i++) {
    await Promise.resolve();
    flushSync();
  }
  return target;
}

async function settle() {
  for (let i = 0; i < 8; i++) {
    await Promise.resolve();
    flushSync();
  }
}

afterEach(() => {
  mounted.forEach((m) => unmount(m));
  mounted = [];
  document.body.innerHTML = '';
});

function button(el: HTMLElement, text: string) {
  return [...el.querySelectorAll('button')].find((b) => b.textContent?.includes(text)) as HTMLButtonElement;
}

describe('AppleSubscribe', () => {
  it('shows price, period, auto-renewal, how to cancel and the legal links next to the button', async () => {
    const el = await render({ status: STATUS, store: store(), sync: vi.fn() });
    const terms = el.querySelector('[data-testid="apple-renewal-terms"]')?.textContent ?? '';
    expect(terms).toContain('Premium Monthly · $10.99/month · auto-renews');
    expect(terms).toContain('renews automatically every month');
    expect(terms).toContain('at least 24 hours before');
    expect(terms).toContain('Settings › Apple ID › Subscriptions');
    expect(terms).toContain('does not cancel an App Store subscription');
    const hrefs = [...el.querySelectorAll('a')].map((a) => a.getAttribute('href'));
    expect(hrefs).toEqual(expect.arrayContaining([LEGAL_URLS.terms, LEGAL_URLS.privacy, LEGAL_URLS.subscription]));
    const consent = el.querySelector<HTMLInputElement>('[data-testid="apple-renewal-consent"]')!;
    expect(consent.checked).toBe(false);
    expect(button(el, 'Subscribe · $10.99/month').disabled).toBe(true);
    expect(button(el, 'Restore Purchases')).toBeTruthy();
  });

  it('buys with the account token and sends the signed transaction to the server', async () => {
    const s = store();
    const sync = vi.fn().mockResolvedValue(SYNCED);
    const onsynced = vi.fn();
    const el = await render({ status: STATUS, store: s, sync, onsynced });
    el.querySelector<HTMLInputElement>('input[value="annual"]')!.click();
    flushSync();
    el.querySelector<HTMLInputElement>('[data-testid="apple-renewal-consent"]')!.click();
    flushSync();
    const buy = button(el, 'Subscribe · $89.99/year');
    expect(buy.disabled).toBe(false);
    buy.click();
    await settle();
    expect(s.purchase).toHaveBeenCalledWith('p.annual', STATUS.app_account_token);
    expect(sync).toHaveBeenCalledWith(['signed.jws.value'], '2026-12');
    expect(onsynced).toHaveBeenCalledWith(SYNCED);
  });

  it('a cancelled Apple sheet shows no error', async () => {
    const s = store({ purchase: vi.fn().mockRejectedValue(new PurchaseCancelled('cancelled')) });
    const sync = vi.fn();
    const el = await render({ status: STATUS, store: s, sync });
    el.querySelector<HTMLInputElement>('[data-testid="apple-renewal-consent"]')!.click();
    flushSync();
    button(el, 'Subscribe').click();
    await settle();
    expect(sync).not.toHaveBeenCalled();
    expect(el.querySelector('[role="alert"]')).toBeNull();
  });

  it('restores purchases', async () => {
    const s = store({ restore: vi.fn().mockResolvedValue(['a.b.c']) });
    const sync = vi.fn().mockResolvedValue(SYNCED);
    const el = await render({ status: STATUS, store: s, sync });
    button(el, 'Restore Purchases').click();
    await settle();
    expect(sync).toHaveBeenCalledWith(['a.b.c']);
    expect(el.textContent).toContain('Purchases restored.');
  });

  it('says when there is nothing to restore', async () => {
    const sync = vi.fn();
    const el = await render({ status: STATUS, store: store(), sync });
    button(el, 'Restore Purchases').click();
    await settle();
    expect(sync).not.toHaveBeenCalled();
    expect(el.textContent).toContain('No App Store subscription was found');
  });

  it('links to the web only on the US storefront and only when the server allows it', async () => {
    const us = await render({ status: STATUS, store: store(), sync: vi.fn() });
    expect(us.querySelector('[data-testid="apple-web-link"] a')?.getAttribute('href')).toBe(STATUS.web_subscribe_url);
    const other = await render({ status: STATUS, store: store({ isUSStorefront: vi.fn().mockResolvedValue(false) }), sync: vi.fn() });
    expect(other.querySelector('[data-testid="apple-web-link"]')).toBeNull();
    const off = await render({ status: { ...STATUS, web_subscribe_url: null }, store: store(), sync: vi.fn() });
    expect(off.querySelector('[data-testid="apple-web-link"]')).toBeNull();
  });

  it('says the web is cheaper, with the web price from Stripe when known', async () => {
    const generic = await render({ status: STATUS, store: store(), sync: vi.fn() });
    expect(generic.querySelector('[data-testid="apple-web-link"] a')?.textContent?.trim()).toBe('Subscribe on the web for a lower price');
    const priced = await render({ status: STATUS, store: store(), sync: vi.fn(), webFromPrice: '$9.99/month' });
    expect(priced.querySelector('[data-testid="apple-web-link"] a')?.textContent?.trim()).toBe('Save on the web — from $9.99/month');
  });

  it('lists the founding product with its spots left, priced by StoreKit', async () => {
    const status: AppleStatus = {
      ...STATUS,
      products: [...STATUS.products, { plan: 'founding', product_id: 'p.founding' }],
      founding: { limit: 100, spots_left: 1 }
    };
    const products = [...PRODUCTS, { identifier: 'p.founding', title: 'Founding', priceString: '$67.99', price: 67.99, currencyCode: 'USD' }];
    const el = await render({ status, store: store({ loadProducts: vi.fn().mockResolvedValue(products) }), sync: vi.fn() });
    const option = el.querySelector<HTMLInputElement>('input[value="founding"]')!;
    expect(option.closest('label')!.textContent).toContain('Founding member');
    expect(option.closest('label')!.textContent).toContain('$67.99/year');
    expect(el.querySelector('[data-testid="apple-founding-note"]')?.textContent).toContain('1 spot left');
    option.click();
    flushSync();
    expect(el.querySelector('[data-testid="apple-renewal-terms"]')?.textContent).toContain("founding price can't be restarted");
  });
});
