import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

// A stand-in for SvelteKit's shallow pushState: same keys it keeps in history.state.
let index = 0;
vi.mock('$app/navigation', () => ({
  pushState: (_url: string, state: Record<string, unknown>) => {
    index++;
    history.pushState({ 'sveltekit:history': index, 'sveltekit:states': state }, '', location.href);
  },
  goto: vi.fn()
}));

import { _resetOverlayHistory, initOverlayHistory, openOverlay, overlayBeforeNavigate } from './historyOverlay.svelte';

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

  it('drops entries left by a reload', async () => {
    history.pushState({ 'sveltekit:history': ++index, 'sveltekit:states': { overlays: ['stale-1'] } }, '', location.href);
    initOverlayHistory();
    await settle();
    expect(overlays()).toHaveLength(0);
  });
});
