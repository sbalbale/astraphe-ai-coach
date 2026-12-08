import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

// A stand-in for SvelteKit's shallow pushState: same keys it keeps in history.state.
let index = 0;
vi.mock('$app/navigation', () => ({
  pushState: (_url: string, state: Record<string, unknown>) => {
    index++;
    history.pushState({ 'sveltekit:history': index, 'sveltekit:states': state }, '', location.href);
  },
  replaceState: (url: string, state: Record<string, unknown>) => {
    history.replaceState({ ...history.state, 'sveltekit:states': state }, '', url || location.href);
  },
  goto: vi.fn()
}));

import {
  _resetOverlayHistory,
  initOverlayHistory,
  openOverlay,
  overlayAfterNavigate,
  overlayBeforeNavigate
} from './historyOverlay.svelte';

const idx = () => history.state?.['sveltekit:history'] as number;
/** A SvelteKit page navigation: a new entry with no overlays. */
function pushPage(path = location.pathname) {
  index++;
  history.pushState({ 'sveltekit:history': index, 'sveltekit:states': {} }, '', path);
  overlayAfterNavigate({ type: 'goto' });
}
const nav = (type: string) => ({ type, to: { url: new URL(location.href) }, willUnload: false, cancel: vi.fn() }) as any;

const overlays = () => (history.state?.['sveltekit:states']?.overlays ?? []) as string[];
/** Wait for our deferred Back step and the popstate it causes. */
const settle = () => new Promise((r) => setTimeout(r, 80));

beforeEach(async () => {
  _resetOverlayHistory();
  // Back to a clean base entry.
  history.replaceState({ 'sveltekit:history': index, 'sveltekit:states': {} }, '', location.href);
});

afterEach(async () => {
  await settle();
});

describe('historyOverlay', () => {
  it('adds an entry on open and closes on Back', async () => {
    const onBack = vi.fn();
    openOverlay(onBack);
    expect(overlays()).toHaveLength(1);
    history.back();
    await settle();
    expect(onBack).toHaveBeenCalledTimes(1);
    expect(overlays()).toHaveLength(0);
  });

  it('removes its own entry when closed another way (no dead Back step)', async () => {
    const onBack = vi.fn();
    const release = openOverlay(onBack);
    expect(overlays()).toHaveLength(1);
    release();
    await settle();
    expect(overlays()).toHaveLength(0);
    expect(onBack).not.toHaveBeenCalled();
  });

  it('nests: Back closes the top overlay first', async () => {
    const a = vi.fn();
    const b = vi.fn();
    openOverlay(a);
    openOverlay(b);
    expect(overlays()).toHaveLength(2);
    history.back();
    await settle();
    expect(b).toHaveBeenCalledTimes(1);
    expect(a).not.toHaveBeenCalled();
    history.back();
    await settle();
    expect(a).toHaveBeenCalledTimes(1);
  });

  it('an outer overlay closed under an open one keeps both entries until the top closes', async () => {
    const releaseA = openOverlay(vi.fn());
    const releaseB = openOverlay(vi.fn());
    releaseA();
    await settle();
    expect(overlays()).toHaveLength(2);
    releaseB();
    await settle();
    expect(overlays()).toHaveLength(0);
  });

  it('a navigation started with an overlay open does not pop behind it', async () => {
    const release = openOverlay(vi.fn());
    overlayBeforeNavigate({ type: 'goto', to: { url: new URL(location.href) }, willUnload: false, cancel: vi.fn() } as any);
    release();
    await settle();
    expect(overlays()).toHaveLength(1); // left for the new page to sit on top of
  });

  it('Back onto a dead entry waits for the page load before stepping over it', async () => {
    const base = idx();
    const release = openOverlay(vi.fn());
    overlayBeforeNavigate(nav('goto')); // palette pick, tab tapped with a popover open, …
    release();
    pushPage();
    const onPop = () => overlayBeforeNavigate(nav('popstate')); // SvelteKit loads the old page
    window.addEventListener('popstate', onPop);
    history.back();
    await settle();
    window.removeEventListener('popstate', onPop);
    // Still on the dead entry: stepping now would cancel SvelteKit's page load.
    expect(idx()).toBe(base + 1);
    overlayAfterNavigate({ type: 'popstate' });
    await settle();
    expect(idx()).toBe(base);
    expect(overlays()).toHaveLength(0);
  });

  it('a dead entry reached without a page load is stepped over at once', async () => {
    const base = idx();
    const release = openOverlay(vi.fn());
    overlayBeforeNavigate(nav('goto'));
    release();
    pushPage();
    history.back();
    await settle();
    await settle();
    expect(idx()).toBe(base);
  });

  it('keeps a URL the page set while the overlay was open', async () => {
    const release = openOverlay(vi.fn());
    history.replaceState({ ...history.state }, '', '?week=2026-11-30'); // the page's own replaceState
    release();
    await settle();
    expect(overlays()).toHaveLength(0);
    expect(location.search).toBe('?week=2026-11-30');
    history.replaceState({ ...history.state }, '', location.pathname);
  });

  it('after a reload emptied the entry, Back goes past it and Forward skips it', async () => {
    const base = idx();
    // SvelteKit has already cleared the page state; the ids were read when the module loaded.
    history.pushState({ 'sveltekit:history': ++index, 'sveltekit:states': {} }, '', location.href);
    initOverlayHistory(['stale-1']);
    await settle();
    expect(idx()).toBe(base);
    history.forward();
    await settle();
    await settle();
    await settle();
    expect(idx()).toBe(base);
    expect(sessionStorage.getItem('astraphe:dead-overlay-entries')).toContain(String(base + 1));
    // A new entry at that index is a live one again.
    index = base; // SvelteKit pushes the next entry at current + 1
    openOverlay(vi.fn());
    expect(sessionStorage.getItem('astraphe:dead-overlay-entries')).toBeNull();
  });

  it('drops entries left by a reload', async () => {
    history.pushState({ 'sveltekit:history': ++index, 'sveltekit:states': { overlays: ['stale-1'] } }, '', location.href);
    initOverlayHistory();
    await settle();
    expect(overlays()).toHaveLength(0);
  });
});
