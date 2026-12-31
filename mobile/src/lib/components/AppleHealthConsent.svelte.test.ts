import { afterEach, describe, expect, it, vi } from 'vitest';
import { flushSync, mount, unmount } from 'svelte';

vi.mock('@capacitor/core', () => ({ Capacitor: { isNativePlatform: () => false } }));
vi.mock('@capacitor/browser', () => ({ Browser: { open: vi.fn() } }));

import AppleHealthConsent from './AppleHealthConsent.svelte';
import { LEGAL_URLS } from '$lib/legalLinks';

let mounted: ReturnType<typeof mount>[] = [];

function render(props: Record<string, unknown>) {
  const target = document.createElement('div');
  document.body.appendChild(target);
  mounted.push(mount(AppleHealthConsent, { target, props: props as never }));
  flushSync();
  return target;
}

afterEach(() => {
  mounted.forEach((m) => unmount(m));
  mounted = [];
  document.body.innerHTML = '';
});

describe('AppleHealthConsent', () => {
  it('states the 5.1.3 commitments and links the health data policy', () => {
    const text = render({ onCancel: vi.fn(), onContinue: vi.fn() }).textContent ?? '';
    expect(text).toContain('only to provide your coaching');
    expect(text).toContain('Never used for advertising');
    expect(text).toContain('never sold');
    expect(text).toContain('Not stored in iCloud');
    expect(text).toContain('never writes to or changes your Apple Health data');
    expect(text).toContain('not medical advice');
    expect(document.querySelector('a')!.getAttribute('href')).toBe(LEGAL_URLS.healthData);
  });

  it('continues only once the box is ticked', () => {
    const onContinue = vi.fn();
    const el = render({ onCancel: vi.fn(), onContinue });
    const button = el.querySelector('[data-testid="healthkit-continue"]') as HTMLButtonElement;
    expect(button.disabled).toBe(true);
    button.click();
    expect(onContinue).not.toHaveBeenCalled();
    (el.querySelector('input[type="checkbox"]') as HTMLInputElement).click();
    flushSync();
    expect(button.disabled).toBe(false);
    button.click();
    expect(onContinue).toHaveBeenCalledOnce();
  });

  it('is disabled while connecting and cancels', () => {
    const onCancel = vi.fn();
    const el = render({ busy: true, onCancel, onContinue: vi.fn() });
    (el.querySelector('input[type="checkbox"]') as HTMLInputElement).click();
    flushSync();
    const [cancel, cont] = Array.from(el.querySelectorAll('button')) as HTMLButtonElement[];
    expect(cont.disabled).toBe(true);
    expect(cont.textContent).toContain('Connecting');
    cancel.click();
    expect(onCancel).toHaveBeenCalledOnce();
  });
});
