/**
 * The phone Coach screen's composer area: the thread scrolls up under the composer, so a
 * suggestion card or reply passing behind it must fade out rather than be cut off by a hard
 * edge, and at the end of the scroll the last card must sit fully clear of that fade. "How the
 * AI works" stays reachable from the (one-line) disclaimer and from the empty-state intro.
 */
import { describe, expect, it } from 'vitest';
import page from './routes/chat/+page.svelte?raw';

/** Tailwind spacing steps (0.25rem each) to px. */
const px = (step: string) => Number(step) * 4;

describe('Coach composer area (phone)', () => {
  const fade = page.match(/<div[^>]*data-testid="composer-fade"[^>]*>/)?.[0] ?? '';

  it('fades the thread out just above the composer, over a matching background', () => {
    expect(fade).not.toBe('');
    expect(fade).toContain('aria-hidden="true"');
    expect(fade).toContain('pointer-events-none'); // taps go through to the card behind it
    expect(fade).toContain('absolute');
    expect(fade).toContain('bottom-full');
    expect(fade).toMatch(/bg-gradient-to-t from-bg0 to-transparent/);
    // The composer block itself is the page background, so the fade meets it with no seam.
    expect(page).toMatch(/'relative bg-bg0 px-4 pt-1'/);
  });

  it('pads the end of the thread by more than the fade, so the last card scrolls fully clear', () => {
    const fadeH = px(fade.match(/\bh-(\d+(?:\.\d+)?)\b/)![1]);
    const listPad = page.match(/'px-5 pt-2 pb-(\d+(?:\.\d+)?)'[^>]*bind:this=\{chatContainer\}/);
    expect(listPad, 'phone thread padding not found').toBeTruthy();
    expect(px(listPad![1])).toBeGreaterThan(fadeH);
  });

  it('leaves the bottom safe-area inset to BottomNav', () => {
    expect(page).not.toMatch(/safe-area-inset-bottom/);
  });

  it('links "How the AI works" from the empty-state intro', () => {
    const intro = page.slice(page.indexOf("I'm an AI coach, not a person."), page.indexOf('aria-label="Suggested questions"'));
    expect(intro).toContain('href={LEGAL_URLS.aiTransparency}');
    expect(intro).toContain('How the AI works');
    expect(intro).toContain('rel="noopener noreferrer"');
  });
});
