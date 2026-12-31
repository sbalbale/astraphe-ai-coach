import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { flushSync, mount, unmount } from 'svelte';

const h = vi.hoisted(() => ({
  profile: { privacy_settings: { share_data: true, marketing: false } as Record<string, unknown> },
  updateProfile: vi.fn(async (_patch: Record<string, unknown>) => {})
}));

vi.mock('$lib/stores/athleteStore.svelte', () => ({
  athleteStore: {
    get profile() {
      return h.profile;
    },
    fetchAll: vi.fn(async () => {}),
    updateProfile: h.updateProfile
  }
}));
vi.mock('$lib/stores/authStore.svelte', () => ({ authStore: { user: { id: 'u1' } } }));
vi.mock('$lib/stores/consentStore.svelte', () => ({
  consentStore: { status: null, refresh: vi.fn(async () => {}), set: vi.fn() }
}));
vi.mock('$lib/api/consents', () => ({ grantConsents: vi.fn(), withdrawConsent: vi.fn() }));
vi.mock('$lib/nav', () => ({ navTo: vi.fn(), backTo: vi.fn() }));
vi.mock('$lib/confirm', () => ({ confirm: vi.fn(async () => true) }));

import Page from './+page.svelte';

let app: ReturnType<typeof mount> | null = null;

async function settle() {
  for (let i = 0; i < 6; i++) {
    await Promise.resolve();
    flushSync();
  }
}

async function render() {
  const target = document.createElement('div');
  document.body.appendChild(target);
  app = mount(Page, { target });
  await settle();
  return target;
}

function switchFor(el: HTMLElement, label: string) {
  return el.querySelector<HTMLButtonElement>(`button[role="switch"][aria-label="${label}"]`);
}

beforeEach(() => {
  h.profile = { privacy_settings: { share_data: true, marketing: false } };
  h.updateProfile.mockClear();
});

afterEach(() => {
  if (app) unmount(app);
  app = null;
  document.body.innerHTML = '';
});

describe('Privacy settings page', () => {
  it('has no "Anonymous AI training" toggle', async () => {
    const el = await render();
    expect(el.textContent).not.toContain('Anonymous AI training');
    expect(el.textContent).not.toContain('share_data');
  });

  it('shows lock-screen details off and coach memory on by default', async () => {
    const el = await render();
    expect(switchFor(el, 'Show details on lock screen')?.getAttribute('aria-checked')).toBe('false');
    expect(switchFor(el, 'Coach memory')?.getAttribute('aria-checked')).toBe('true');
    expect(el.textContent).toContain('Your readiness is ready');
  });

  it('explains coach memories and links to where they can be seen', async () => {
    const el = await render();
    const link = Array.from(el.querySelectorAll('a')).find((a) => a.textContent?.includes('Coach memories'));
    expect(link?.getAttribute('href')).toBe('/profile/privacy/memories');
    expect(el.textContent).toContain('Deleting your account deletes all of them');
  });

  it('saves the opt-in and drops the retired share_data key', async () => {
    const el = await render();
    switchFor(el, 'Show details on lock screen')!.click();
    await settle();
    expect(h.updateProfile).toHaveBeenCalledTimes(1);
    const saved = h.updateProfile.mock.calls[0][0].privacy_settings as Record<string, unknown>;
    expect(saved).toEqual({ marketing: false, lock_screen_details: true, memory_extraction: true });
  });

  it('turning coach memory off saves memory_extraction: false', async () => {
    h.profile = { privacy_settings: { marketing: true, lock_screen_details: true } };
    const el = await render();
    switchFor(el, 'Coach memory')!.click();
    await settle();
    const saved = h.updateProfile.mock.calls[0][0].privacy_settings as Record<string, unknown>;
    expect(saved).toEqual({ marketing: true, lock_screen_details: true, memory_extraction: false });
  });

  it('keeps the consent block', async () => {
    const el = await render();
    expect(el.querySelector('section[aria-label="Your consents"]')).not.toBeNull();
  });
});
