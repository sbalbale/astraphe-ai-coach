/**
 * Unsaved-changes guard for forms.
 *
 *   const guard = useUnsavedChanges(() => isDirty);
 *   // after a successful save that navigates away on purpose:
 *   guard.allowNextNavigation();
 *
 * Call it during component init (it registers SvelteKit's beforeNavigate). While `isDirty()`
 * is true:
 * - in-app navigation (links, the back link, browser or phone Back, goto) is held and the
 *   app's confirm dialog asks "Discard changes?". Keep editing cancels; Discard carries on to
 *   where the user was going (for Back, by stepping back again once the dialog has closed);
 * - closing the tab or reloading shows the browser's own "Leave site?" prompt (SvelteKit
 *   routes beforeunload through beforeNavigate as type 'leave').
 */
import { afterNavigate, beforeNavigate, goto } from '$app/navigation';
import { confirm, type ConfirmOptions } from '$lib/confirm';
import { isReplacing } from '$lib/nav';

const INDEX_KEY = 'sveltekit:history';

function historyIndex(): number | null {
  const i = typeof history !== 'undefined' ? history.state?.[INDEX_KEY] : null;
  return typeof i === 'number' ? i : null;
}

/**
 * Wait (briefly) until the browser is back on history entry `idx` and history has been still
 * for `quietMs`. Quiet matters: after a quick double Back the browser passes through `idx`
 * on its way to the second Back's entry, and a dialog opened then would push its own entry
 * from the wrong place (and the prompt was lost).
 */
export async function settleAt(
  idx: number | null,
  { timeoutMs = 1500, quietMs = 120 }: { timeoutMs?: number; quietMs?: number } = {}
): Promise<void> {
  if (idx == null || typeof window === 'undefined') return;
  let lastMove = Date.now();
  const onPop = () => (lastMove = Date.now());
  window.addEventListener('popstate', onPop);
  try {
    const start = Date.now();
    while (Date.now() - start < timeoutMs) {
      if (historyIndex() === idx && Date.now() - lastMove >= quietMs) return;
      await new Promise((r) => setTimeout(r, 20));
    }
  } finally {
    window.removeEventListener('popstate', onPop);
  }
}

export const DISCARD_CHANGES: ConfirmOptions = {
  title: 'Discard changes?',
  message: "You have changes that aren't saved. Leave this page and lose them?",
  confirmText: 'Discard',
  cancelText: 'Keep editing',
  confirmTone: 'danger'
};

export function useUnsavedChanges(isDirty: () => boolean, options: Partial<ConfirmOptions> = {}) {
  let bypass = false;
  let asking = false;
  // The entry this form lives on, so a Back that was held can be replayed from it.
  let homeIndex: number | null = historyIndex();
  afterNavigate(() => {
    homeIndex = historyIndex();
  });

  beforeNavigate((nav) => {
    if (bypass || !isDirty()) return;

    if (nav.type === 'leave') {
      // Reload / close tab: the browser shows its own prompt.
      nav.cancel();
      return;
    }
    if (!nav.to) return;
    nav.cancel();
    if (asking) return;
    asking = true;

    const href = nav.to.url.href;
    const external = nav.willUnload;
    // backTo's "‹ Profile" replaces this entry: keep that when replaying it.
    const replace = isReplacing(nav.to.url);
    const delta = nav.type === 'popstate' ? nav.delta : null;

    void (async () => {
      // A held Back: SvelteKit puts the entry back first; open the dialog after that.
      if (delta != null) await settleAt(homeIndex);
      const ok = await confirm({ ...DISCARD_CHANGES, ...options });
      asking = false;
      if (!ok) return;
      bypass = true;
      try {
        if (external) {
          location.href = href;
        } else if (delta != null) {
          // Let the dialog's own history entry go first, then replay the Back.
          await settleAt(homeIndex);
          history.go(delta);
        } else {
          // Let the dialog's own history entry go first, so it isn't left behind the new page.
          await settleAt(homeIndex);
          await goto(href, { keepFocus: true, noScroll: true, replaceState: replace });
        }
      } catch {
        bypass = false;
      }
    })();
  });

  return {
    /** Let the next navigation through without asking (e.g. right after saving). */
    allowNextNavigation() {
      bypass = true;
    },
    /** Re-read which history entry this form is on (call after a replaceState of its own). */
    resetHome() {
      homeIndex = historyIndex();
    }
  };
}
