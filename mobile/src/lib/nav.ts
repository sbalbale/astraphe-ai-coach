import { goto } from '$app/navigation';
import { isCapacitorInternalPath } from './capacitorPaths';

/**
 * Client-side nav — avoids full document loads that break iOS PWA standalone.
 * `path` is dynamic (tab ids, hrefs from data), so — like the same-origin
 * link handler below — it goes straight to `goto()` rather than `resolve()`,
 * whose typed-route overloads only accept statically-known literal routes.
 */
export function navTo(path: string): void {
	if (isCapacitorInternalPath(path)) return;
	void goto(path, { keepFocus: true, noScroll: true });
}

/** Catch any remaining same-origin <a href> (profile menu, etc.) on iOS PWA. */
export function installInAppLinkInterceptor(): () => void {
	if (typeof document === 'undefined') return () => {};

	const handler = (e: MouseEvent) => {
		if (e.defaultPrevented || e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) {
			return;
		}
		const anchor = (e.target as Element)?.closest?.('a[href]');
		if (!anchor || anchor.hasAttribute('download')) return;

		const href = anchor.getAttribute('href');
		if (
			!href ||
			href.startsWith('#') ||
			href.startsWith('/auth') ||
			href.startsWith('mailto:') ||
			href.startsWith('tel:') ||
			href.startsWith('javascript:')
		) {
			return;
		}

		let url: URL;
		try {
			url = new URL(href, location.href);
		} catch {
			return;
		}
		if (url.origin !== location.origin) return;
		// Capacitor's native file server (`/_capacitor_file_/…`) is never an app page: block the
		// navigation outright rather than letting the WebView load it.
		if (isCapacitorInternalPath(url.pathname)) {
			e.preventDefault();
			return;
		}

		e.preventDefault();
		void goto(url.pathname + url.search + url.hash, { keepFocus: true, noScroll: true });
	};

	document.addEventListener('click', handler, true);
	return () => document.removeEventListener('click', handler, true);
}

/*
 * Which in-app page each history entry holds, by SvelteKit's history index, so an
 * "‹ Profile" button can step back to the page it names instead of stacking a new copy
 * of it. Kept in sessionStorage so it survives a reload. The root layout records every
 * navigation (afterNavigate → recordHistoryEntry).
 */
const HISTORY_PATHS_KEY = 'astraphe:history-paths';
const INDEX_KEY = 'sveltekit:history';

function historyIndex(): number | null {
  if (typeof history === 'undefined') return null;
  const i = history.state?.[INDEX_KEY];
  return typeof i === 'number' ? i : null;
}

function readHistoryPaths(): Record<string, string> {
  try {
    const raw = sessionStorage.getItem(HISTORY_PATHS_KEY);
    const v = raw ? JSON.parse(raw) : null;
    return v && typeof v === 'object' ? (v as Record<string, string>) : {};
  } catch {
    return {};
  }
}

/** Root layout, afterNavigate: remember which page the current history entry shows. */
export function recordHistoryEntry(url: URL): void {
  const idx = historyIndex();
  if (idx == null || typeof sessionStorage === 'undefined') return;
  const map = readHistoryPaths();
  map[idx] = url.pathname + url.search;
  // Entries ahead of this one are gone once a new page is pushed; keep the map small.
  for (const k of Object.keys(map)) if (Number(k) > idx || Number(k) < idx - 50) delete map[k];
  try {
    sessionStorage.setItem(HISTORY_PATHS_KEY, JSON.stringify(map));
  } catch {
    // storage full or blocked: back buttons just navigate
  }
}

/** The in-app page on the history entry before this one, if we know it. */
export function previousEntryPath(): string | null {
  const idx = historyIndex();
  if (idx == null || typeof sessionStorage === 'undefined') return null;
  return readHistoryPaths()[idx - 1] ?? null;
}

/**
 * "‹ Back to X": step back in history when the previous entry is X (so Back after it
 * doesn't return here), otherwise go to X in place of this entry. `anyPrevious` steps
 * back to whatever in-app page came before (for pages reached from many places).
 */
export function backTo(href: string, opts: { anyPrevious?: boolean } = {}): void {
  const prev = previousEntryPath();
  const target = new URL(href, 'http://x').pathname;
  if (prev && (opts.anyPrevious || new URL(prev, 'http://x').pathname === target)) {
    history.back();
    return;
  }
  void gotoReplacing(href);
}

/**
 * The URL of a replaceState goto that is starting. beforeNavigate can't see goto's options, so
 * a navigation held there (the unsaved-changes prompt) would replay as a push without this.
 */
let replacingHref: string | null = null;

/** goto(href, { replaceState: true }) that beforeNavigate handlers can recognise (isReplacing). */
export function gotoReplacing(href: string): Promise<void> {
  const abs = new URL(href, location.href).href;
  replacingHref = abs;
  return Promise.resolve(goto(href, { keepFocus: true, noScroll: true, replaceState: true })).finally(() => {
    if (replacingHref === abs) replacingHref = null;
  });
}

/** In beforeNavigate: was this navigation started by gotoReplacing? */
export function isReplacing(url: URL): boolean {
  return replacingHref != null && replacingHref === url.href;
}
