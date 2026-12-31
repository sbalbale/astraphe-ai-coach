import { afterEach, describe, expect, it, vi } from 'vitest';
import { flushSync, mount, unmount } from 'svelte';

vi.mock('$app/navigation', () => ({ goto: vi.fn() }));
vi.mock('$lib/supabase', () => ({ supabase: { auth: {} } }));
vi.mock('$lib/stores/authStore.svelte', () => ({
  authStore: { user: { email: 'jo@example.com', app_metadata: { providers: ['email'] }, identities: [] } }
}));
vi.mock('$lib/stores/athleteStore.svelte', () => ({ athleteStore: { deleteAccount: vi.fn() } }));
vi.mock('$lib/components/SubpageHeader.svelte', async () => ({
  default: (await import('$lib/components/ui/Spinner.svelte')).default
}));

import Page from './+page.svelte';
import { APPLE_MANAGE_URL } from '$lib/utils/appleBilling';

let mounted: ReturnType<typeof mount>[] = [];

afterEach(() => {
  mounted.forEach((m) => unmount(m));
  mounted = [];
  document.body.innerHTML = '';
});

describe('Delete account', () => {
  it("says deleting doesn't cancel an App Store subscription and links to manage it", () => {
    const target = document.createElement('div');
    document.body.appendChild(target);
    mounted.push(mount(Page, { target }));
    flushSync();
    const note = target.querySelector('[data-testid="apple-subscription-note"]')!;
    expect(note.textContent).toContain("Deleting your account doesn't cancel an App Store subscription");
    expect(note.textContent).toContain('Settings › [your name] › Subscriptions');
    expect(note.querySelector('a')?.getAttribute('href')).toBe(APPLE_MANAGE_URL);
  });
});
