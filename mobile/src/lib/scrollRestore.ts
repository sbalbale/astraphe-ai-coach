/**
 * Scroll position for the app's own scroll container (the layout's `overflow-y-auto` div;
 * the window itself never scrolls, so SvelteKit's built-in restoration doesn't apply).
 *
 *  - Forward to another page (link, goto, navTo): starts at the top.
 *  - Same page, sub-view change (e.g. /training → /training?workout_id=…): starts at the top.
 *  - Same page, other query change (week switching) or a replaceState goto: keeps position.
 *  - Back / Forward: restores the position that history entry had when it was left.
 *
 * Positions are kept per SvelteKit history index (in sessionStorage, so a reload keeps them).
 * Wired once in the root layout:
 *
 *   const scroll = createScrollRestorer(() => scroller);
 *   beforeNavigate(scroll.before);
 *   afterNavigate(scroll.after);
 */
import type { AfterNavigate, BeforeNavigate } from '@sveltejs/kit';

const STORAGE_KEY = 'astraphe:scroll:v1';
const INDEX_KEY = 'sveltekit:history';

/** Query params that switch a page to a different screen (detail views). */
export const SUBVIEW_PARAMS = ['workout_id'];

/** True when going from `from` to `to` shows a different screen (so it should start at the top). */
export function isNewScreen(from: URL | null | undefined, to: URL | null | undefined): boolean {
  if (!from || !to) return true;
  if (from.pathname !== to.pathname) return true;
  return SUBVIEW_PARAMS.some((p) => from.searchParams.get(p) !== to.searchParams.get(p));
}

function historyIndex(): number | null {
  if (typeof history === 'undefined') return null;
  const i = history.state?.[INDEX_KEY];
  return typeof i === 'number' ? i : null;
}

function load(): Record<string, number> {
  try {
    const raw = sessionStorage.getItem(STORAGE_KEY);
    const parsed = raw ? JSON.parse(raw) : {};
    return parsed && typeof parsed === 'object' ? parsed : {};
  } catch {
    return {};
  }
}

export function createScrollRestorer(getScroller: () => HTMLElement | null | undefined) {
  const saved: Record<string, number> = typeof sessionStorage !== 'undefined' ? load() : {};
  let current: number | null = historyIndex();
  let cancelRestore: (() => void) | null = null;

  function persist() {
    try {
      sessionStorage.setItem(STORAGE_KEY, JSON.stringify(saved));
    } catch {
      /* private mode / quota: positions just won't survive a reload */
    }
  }

  /** Set scrollTop, retrying for a moment while the page is still filling in. */
  function scrollTo(el: HTMLElement, top: number) {
    cancelRestore?.();
    el.scrollTop = top;
    if (top <= 0 || Math.abs(el.scrollTop - top) <= 1) return;
    let frame = 0;
    const until = performance.now() + 1500;
    const stop = () => {
      cancelAnimationFrame(frame);
      el.removeEventListener('wheel', stop);
      el.removeEventListener('touchstart', stop);
      el.removeEventListener('keydown', stop);
      cancelRestore = null;
    };
    const tick = () => {
      el.scrollTop = top;
      if (Math.abs(el.scrollTop - top) <= 1 || performance.now() > until) return stop();
      frame = requestAnimationFrame(tick);
    };
    // The user scrolling wins over a restore that is still waiting for content.
    el.addEventListener('wheel', stop, { passive: true });
    el.addEventListener('touchstart', stop, { passive: true });
    el.addEventListener('keydown', stop);
    cancelRestore = stop;
    frame = requestAnimationFrame(tick);
  }

  return {
    /** beforeNavigate: remember where the entry being left was scrolled to. */
    before(_nav: BeforeNavigate) {
      const el = getScroller();
      if (el && current != null) {
        saved[current] = el.scrollTop;
        persist();
      }
    },
    /** afterNavigate: restore on Back/Forward, top for a new screen, else leave it. */
    after(nav: AfterNavigate) {
      const prev = current;
      current = historyIndex();
      const el = getScroller();
      if (!el || nav.type === 'enter') return;
      if (nav.type === 'popstate') {
        scrollTo(el, current != null ? (saved[current] ?? 0) : 0);
        return;
      }
      // replaceState goto (same history slot): a sub-view swap in place, keep position.
      if (current != null && current === prev) return;
      if (isNewScreen(nav.from?.url, nav.to?.url)) scrollTo(el, 0);
    }
  };
}
