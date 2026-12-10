/**
 * Back closes overlays first.
 *
 * While an overlay (modal, sheet, popover, full-screen map) is open it owns a shallow history
 * entry, so the phone's Back gesture / the browser's Back button closes it instead of leaving
 * the page. Closing it any other way (its button, Esc, the backdrop, code, a resize that
 * unmounts it, the component being destroyed) removes that entry again, so Back never has a
 * dead step. Overlays nest: a modal opened from a sheet sits above it, and Back closes the
 * modal first, then the sheet.
 *
 * Three ways to use it, all built on `openOverlay`:
 *
 *   // 1. An element that only exists while the overlay is open:
 *   {#if open}<div role="dialog" use:historyOverlay={() => (open = false)}>…</div>{/if}
 *
 *   // 2. A component with a boolean (runs in component init, like $effect):
 *   useHistoryOverlay(() => show, () => onClose());
 *
 *   // 3. By hand: call the returned function when the overlay closes for any reason.
 *   const release = openOverlay(() => (open = false));
 *
 * The root layout must call `initOverlayHistory()` on mount and pass every navigation through
 * `overlayBeforeNavigate` (beforeNavigate) and `overlayAfterNavigate` (afterNavigate).
 *
 * Dead entries. Leaving a page while an overlay is open (a palette pick, a tab tapped with a
 * popover open, Discard on an unsaved-changes prompt) leaves that overlay's entry behind the new
 * page: the navigation can't wait for our Back step without losing its own options (replaceState
 * and so on). Back onto such an entry is a page navigation for SvelteKit (it shows the old page),
 * and only once that has finished do we step over the dead entry. Stepping straight away turned
 * SvelteKit's page load into a URL-only change, leaving the new page's content under the old URL.
 *
 * Reloading with an overlay open: SvelteKit drops the entry's page state on reload, so the ids
 * are read when this module loads (before that happens), the entry is stepped back over, and
 * stepping Forward onto it again later skips it.
 */
import { goto, pushState, replaceState } from '$app/navigation';
import type { BeforeNavigate } from '@sveltejs/kit';
import { untrack } from 'svelte';

const STATES_KEY = 'sveltekit:states';
const INDEX_KEY = 'sveltekit:history';

function readStack(state: unknown): string[] {
  const st = (state as Record<string, unknown> | null)?.[STATES_KEY];
  const o = st && typeof st === 'object' ? (st as Record<string, unknown>).overlays : null;
  return Array.isArray(o) ? o.filter((x): x is string => typeof x === 'string') : [];
}

/** Overlay ids on the entry the page was (re)loaded on, read before SvelteKit clears them. */
const bootStack: string[] = typeof history !== 'undefined' ? readStack(history.state) : [];
/**
 * History indexes of overlay entries a reload emptied: Back/Forward steps over them. Kept in
 * sessionStorage, since stepping onto them can load the app afresh (from another document).
 */
const DEAD_KEY = 'astraphe:dead-overlay-entries';
const deadIndexes = new Set<number>(loadDead());

function loadDead(): number[] {
  try {
    const v = JSON.parse(sessionStorage.getItem(DEAD_KEY) ?? '[]');
    return Array.isArray(v) ? v.filter((x): x is number => typeof x === 'number') : [];
  } catch {
    return [];
  }
}

function saveDead() {
  try {
    if (deadIndexes.size) sessionStorage.setItem(DEAD_KEY, JSON.stringify([...deadIndexes].slice(-50)));
    else sessionStorage.removeItem(DEAD_KEY);
  } catch {
    // storage blocked: the skip just doesn't survive a page load
  }
}
/**
 * A dead entry reached by Back/Forward, waiting to be stepped over. `loading` once SvelteKit has
 * started a page navigation for it: we then step only after that navigation has finished.
 */
type Skip = { n: number; dir: number; loading: boolean };
let pendingSkip: Skip | null = null;

type OpenOverlay = { close: () => void; pushed: boolean };

/** Overlays that are open now, by id. */
const open = new Map<string, OpenOverlay>();
/** Overlay ids on the current history entry, as it will be once pending pops land. */
let entryStack: string[] = [];
/** Open overlays whose entries a page navigation left behind: never pop for them. */
const abandoned = new Set<string>();
let toPop = 0;
let popTimer: ReturnType<typeof setTimeout> | null = null;
let inflight: { promise: Promise<void>; resolve: () => void } | null = null;
/**
 * The URL when our own Back step (closing an overlay another way) started. A page may have
 * changed its URL in place while the overlay was open (picking a week from the week picker
 * writes ?week=); stepping back onto the entry under the overlay must keep that change.
 */
let keepUrl: string | null = null;
let lastIndex: number | null = null;
let installed = false;
let seq = 0;

function states(): Record<string, unknown> {
  const s = typeof history !== 'undefined' ? history.state?.[STATES_KEY] : null;
  return s && typeof s === 'object' ? (s as Record<string, unknown>) : {};
}

function stackOf(st: Record<string, unknown>): string[] {
  const o = st.overlays;
  return Array.isArray(o) ? o.filter((x): x is string => typeof x === 'string') : [];
}

function currentIndex(): number | null {
  const i = history.state?.[INDEX_KEY];
  return typeof i === 'number' ? i : null;
}

function beginInflight() {
  if (inflight) return;
  let resolve!: () => void;
  const promise = new Promise<void>((r) => (resolve = r));
  const entry = { promise, resolve };
  inflight = entry;
  // Never wait forever (e.g. history.go(1) with nothing ahead fires no popstate).
  setTimeout(() => {
    if (inflight === entry) {
      inflight = null;
      keepUrl = null;
      resolve();
    }
  }, 1000);
}

function settleInflight() {
  const f = inflight;
  inflight = null;
  f?.resolve();
}

function flushPop() {
  popTimer = null;
  const n = toPop;
  toPop = 0;
  if (n <= 0) return;
  beginInflight();
  keepUrl = location.href;
  history.go(-n);
}

function schedulePop(n: number) {
  toPop += n;
  // A macrotask later, so a navigation started in the same handler (close, then goto)
  // can take the entry over instead of racing a Back against the new page.
  if (!popTimer) popTimer = setTimeout(flushPop, 0);
}

/** Resolves once our own Back steps have landed. */
async function afterPops(): Promise<void> {
  while (popTimer || inflight) {
    if (inflight) await inflight.promise;
    else await new Promise((r) => setTimeout(r, 0));
  }
}

/** Step over history entries whose overlays are no longer open (left by reload or navigation). */
function skipDead(n: number, dir: number) {
  beginInflight();
  if (dir > 0) {
    // Forward into a closed overlay's entry: keep going forward, or come back if nothing is ahead.
    const at = currentIndex();
    history.go(1);
    setTimeout(() => {
      if (currentIndex() === at) history.go(-n);
    }, 150);
  } else {
    history.go(-n);
  }
}

/** A new entry at `idx` drops everything ahead of it: those indexes are no longer dead. */
function forgetDeadFrom(idx: number | null) {
  if (idx == null) return;
  const before = deadIndexes.size;
  for (const i of [...deadIndexes]) if (i >= idx) deadIndexes.delete(i);
  if (deadIndexes.size !== before) saveDead();
}

function runSkip(skip: Skip) {
  if (pendingSkip !== skip) return;
  pendingSkip = null;
  skipDead(skip.n, skip.dir);
}

/**
 * Step over a dead entry, but not while SvelteKit is loading a page for it. SvelteKit's
 * beforeNavigate for this popstate (which marks the skip `loading`) comes a few microtasks
 * after the event, so decide on the next macrotask.
 */
function scheduleSkip(n: number, dir: number) {
  const skip: Skip = { n, dir, loading: false };
  pendingSkip = skip;
  beginInflight();
  setTimeout(() => {
    if (pendingSkip === skip && !skip.loading) runSkip(skip);
  }, 0);
}

function onPopState() {
  const stack = stackOf(states());
  const idx = currentIndex();
  const dir = lastIndex != null && idx != null ? Math.sign(idx - lastIndex) || -1 : -1;
  lastIndex = idx;
  settleInflight();
  pendingSkip = null;

  const kept = keepUrl;
  keepUrl = null;
  if (kept && kept !== location.href && !stack.some((id) => !open.has(id))) {
    // After SvelteKit has handled this popstate (its listener may run after ours), or its
    // history index would be stale.
    setTimeout(() => {
      if (currentIndex() !== idx || location.href === kept) return;
      try {
        replaceState(kept, states() as App.PageState);
      } catch {
        // router not started: leave the URL
      }
    }, 0);
  }

  if (idx != null && deadIndexes.has(idx)) {
    // An overlay entry a reload emptied: step over it.
    entryStack = [];
    scheduleSkip(1, dir);
    return;
  }

  // Back (or Forward) left these overlays' entries: close them.
  for (const [id, rec] of [...open]) {
    if (rec.pushed && !stack.includes(id)) {
      open.delete(id);
      abandoned.delete(id);
      rec.close();
    }
  }

  const dead = stack.findIndex((id) => !open.has(id));
  if (dead >= 0) {
    entryStack = stack.slice(0, dead);
    scheduleSkip(stack.length - dead, dir);
    return;
  }
  entryStack = stack;
}

function install() {
  if (installed || typeof window === 'undefined') return;
  installed = true;
  window.addEventListener('popstate', onPopState);
}

/**
 * Give an overlay a history entry. `onBack` runs when Back (or Forward past it) closes it;
 * it should set the overlay's open state to false. Call the returned `release` whenever the
 * overlay closes for any reason (calling it after `onBack` is fine; it does nothing then).
 */
export function openOverlay(onBack: () => void): () => void {
  if (typeof window === 'undefined') return () => {};
  install();
  const id = `${Date.now().toString(36)}-${(++seq).toString(36)}`;
  const rec: OpenOverlay = { close: onBack, pushed: false };
  open.set(id, rec);

  const push = () => {
    if (open.get(id) !== rec) return; // closed before the entry could be added
    const st = states();
    const stack = [...stackOf(st), id];
    try {
      pushState('', { ...st, overlays: stack } as App.PageState);
    } catch {
      return; // router not started yet: the overlay just works without an entry
    }
    rec.pushed = true;
    entryStack = stack;
    lastIndex = currentIndex();
    forgetDeadFrom(lastIndex);
  };
  if (popTimer || inflight) void afterPops().then(push);
  else push();

  return () => releaseOverlay(id);
}

function releaseOverlay(id: string) {
  if (!open.has(id)) return; // Back already closed it
  open.delete(id);
  if (abandoned.delete(id)) return;
  if (!entryStack.includes(id)) return;
  // Pop every closed entry at the top. When an overlay above this one is still open (a
  // confirm opened from a popover), this entry stays until that one closes too; Back from
  // there skips it.
  let n = 0;
  while (entryStack.length && !open.has(entryStack[entryStack.length - 1])) {
    entryStack = entryStack.slice(0, -1);
    n++;
  }
  if (n) schedulePop(n);
}

/**
 * Svelte action: the element's lifetime is the overlay's lifetime (render it inside
 * `{#if open}`). `onBack` runs on Back and should close the overlay.
 */
export function historyOverlay(node: HTMLElement, onBack: () => void) {
  let cb = onBack;
  const release = openOverlay(() => cb());
  return {
    update(next: () => void) {
      cb = next;
    },
    destroy() {
      release();
    }
  };
}

/**
 * For components that keep a boolean: while `isOpen()` is true the overlay owns a history
 * entry; Back calls `onBack`. Call during component init (it registers an $effect).
 */
export function useHistoryOverlay(isOpen: () => boolean, onBack: () => void) {
  $effect(() => {
    if (!isOpen()) return;
    return untrack(() => openOverlay(() => onBack()));
  });
}

/** Root layout, on mount: drop overlay entries left by a reload, so Back has no dead steps. */
export function initOverlayHistory(loadedStack: string[] = bootStack) {
  if (typeof window === 'undefined') return;
  install();
  lastIndex = currentIndex();
  // SvelteKit has usually emptied the entry's page state by now; the ids read when this module
  // loaded still say it was an overlay entry.
  const now = stackOf(states());
  const stack = (now.length ? now : loadedStack).filter((id) => !open.has(id));
  if (stack.length) {
    entryStack = [];
    // This entry and the overlay entries under it: Forward onto them later skips them too.
    const idx = currentIndex();
    if (idx != null) {
      for (let i = 0; i < stack.length; i++) deadIndexes.add(idx - i);
      saveDead();
    }
    beginInflight();
    history.go(-stack.length);
  }
}

/**
 * Root layout: `beforeNavigate(overlayBeforeNavigate)`. A page navigation started while an
 * overlay entry is current (e.g. "Open workout" inside a modal) takes over that entry
 * instead of racing a Back step against it; the left-behind entry is skipped on Back.
 */
export function overlayBeforeNavigate(nav: BeforeNavigate) {
  if (nav.type === 'popstate') {
    // SvelteKit is loading a page for the entry Back/Forward reached: if that entry is dead,
    // step over it only once the page is in (overlayAfterNavigate).
    if (pendingSkip) pendingSkip.loading = true;
    return;
  }
  if (nav.willUnload || !nav.to) return;
  if (inflight) {
    // One of our Back steps is still landing: navigate once it has.
    nav.cancel();
    const href = nav.to.url.href;
    void inflight.promise.then(() => goto(href, { keepFocus: true, noScroll: true }));
    return;
  }
  if (popTimer) {
    clearTimeout(popTimer);
    popTimer = null;
    toPop = 0;
  }
  for (const id of entryStack) if (open.has(id)) abandoned.add(id);
  entryStack = [];
}

/** Root layout: `afterNavigate(overlayAfterNavigate)`, so Back/Forward direction stays known. */
export function overlayAfterNavigate(nav?: { type: string }) {
  if (typeof window === 'undefined') return;
  lastIndex = currentIndex();
  // A new page entry: the history ahead of it is gone, and its index may be reused.
  if (nav && nav.type !== 'popstate' && nav.type !== 'enter') forgetDeadFrom(lastIndex);
  entryStack = stackOf(states());
  if (pendingSkip?.loading) runSkip(pendingSkip);
}

/** Test hook: forget all state. */
export function _resetOverlayHistory() {
  open.clear();
  abandoned.clear();
  entryStack = [];
  toPop = 0;
  if (popTimer) clearTimeout(popTimer);
  popTimer = null;
  inflight = null;
  keepUrl = null;
  lastIndex = null;
  pendingSkip = null;
  deadIndexes.clear();
  saveDead();
}
