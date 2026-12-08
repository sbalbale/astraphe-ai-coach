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

const INDEX_KEY = 'sveltekit:history';

function historyIndex(): number | null {
  const i = typeof history !== 'undefined' ? history.state?.[INDEX_KEY] : null;
  return typeof i === 'number' ? i : null;
}

/** Wait (briefly) until the browser is back on history entry `idx`. */
async function settleAt(idx: number | null, timeoutMs = 1000): Promise<void> {
  if (idx == null) return;
  const start = Date.now();
  while (historyIndex() !== idx && Date.now() - start < timeoutMs) {
    await new Promise((r) => setTimeout(r, 20));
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
          await goto(href, { keepFocus: true, noScroll: true });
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
