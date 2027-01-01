/**
 * Keyboard and focus behaviour for the iOS app (Capacitor, WKWebView) and phone browsers.
 *
 * - The page is lifted by the on-screen keyboard's height through `--keyboard-inset` on
 *   <html> (app.css pads <body> by it, and `.keyboard-avoid` moves fixed sheets up).
 *   capacitor.config.ts sets the Keyboard plugin's resize mode to `none`: its `native` and
 *   `body` modes resize only after the keyboard has finished sliding in, so the field was
 *   covered for half a second and then the page jumped. In the app, the plugin's
 *   keyboardWillShow event gives the height as the slide starts. In a browser, the visual
 *   viewport gives it.
 * - `html.keyboard-open` is set while the keyboard is up (the bottom tab bar hides, as a
 *   native tab bar is covered by the keyboard).
 * - The focused field is scrolled into view once the keyboard is up.
 * - A tap outside any field or control closes the keyboard (iOS leaves it open otherwise).
 * - Return follows `enterkeyhint`: `next` moves to the next field, `done` closes the keyboard
 *   (handleEnterKey); `go` / `send` / `search` submit as usual.
 * - The app's prev / next / Done bar shows only above the number pad, which has no return
 *   key, and never above the Coach composer.
 * - The app's viewport gets `maximum-scale=1`, so iOS never zooms in on a focused field.
 *   Capacitor already turns pinch-zoom off in its web view (`zoomEnabled` defaults to false),
 *   so this takes nothing away. The browser build keeps pinch-zoom and relies on 16px fields.
 */
import { Capacitor } from '@capacitor/core';

/** Below this, a shrunken visual viewport is browser chrome (URL bar), not a keyboard. */
export const MIN_KEYBOARD_PX = 100;

const NON_TEXT_INPUT_TYPES = new Set([
  'button',
  'checkbox',
  'color',
  'file',
  'hidden',
  'image',
  'radio',
  'range',
  'reset',
  'submit'
]);

/** A field that brings up the keyboard: text-like inputs, textareas and contenteditable. */
export function isTextEntry(el: Element | null | undefined): el is HTMLElement {
  if (!el || !(el instanceof HTMLElement)) return false;
  if (el instanceof HTMLTextAreaElement) return !el.readOnly && !el.disabled;
  if (el instanceof HTMLInputElement) {
    return !NON_TEXT_INPUT_TYPES.has(el.type) && !el.readOnly && !el.disabled;
  }
  return el.isContentEditable === true;
}

/**
 * The keyboard's height from the visual viewport (browsers, where the layout viewport keeps
 * its size and the keyboard shrinks the visual one). 0 when the gap is too small to be one.
 */
export function keyboardInsetFromViewport(
  layoutHeight: number,
  vv: { height: number; offsetTop: number; scale?: number }
): number {
  // Pinch-zoomed in, the visual viewport is smaller too: that is not a keyboard.
  if (vv.scale != null && Math.abs(vv.scale - 1) > 0.01) return 0;
  const inset = Math.round(layoutHeight - vv.height - vv.offsetTop);
  return inset >= MIN_KEYBOARD_PX ? inset : 0;
}

/** The app's viewport meta content with `maximum-scale=1` (idempotent). */
export function nativeViewportContent(content: string): string {
  const parts = content
    .split(',')
    .map((p) => p.trim())
    .filter((p) => p && !/^maximum-scale\s*=/i.test(p));
  parts.push('maximum-scale=1');
  return parts.join(', ');
}

/**
 * Taps on these keep the keyboard open: fields, controls (Send, the attach button, a
 * segmented choice), links, and anything marked `data-keep-keyboard`.
 */
const KEEPS_KEYBOARD = [
  'input',
  'textarea',
  'select',
  'button',
  'a[href]',
  'label',
  'summary',
  '[contenteditable]:not([contenteditable="false"])',
  '[role="button"]',
  '[role="link"]',
  '[role="option"]',
  '[role="menuitem"]',
  '[role="tab"]',
  '[role="switch"]',
  '[role="checkbox"]',
  '[role="radio"]',
  '[role="slider"]',
  '[role="combobox"]',
  '[data-keep-keyboard]'
].join(', ');

/** Whether a tap on `target` should close the keyboard that `active` has open. */
export function shouldDismissOnTap(target: EventTarget | null, active: Element | null): boolean {
  if (!isTextEntry(active)) return false;
  if (!(target instanceof Element)) return false;
  if (active.contains(target)) return false;
  return !target.closest(KEEPS_KEYBOARD);
}

function isShown(el: HTMLElement): boolean {
  if (el.hidden) return false;
  // jsdom has no layout: getClientRects is empty there, so only trust it in a real browser.
  if (typeof el.checkVisibility === 'function') return el.checkVisibility();
  return true;
}

/** The field after `from` in its form (or the page, outside a form), skipping hidden ones. */
export function nextTextField(from: HTMLElement): HTMLElement | null {
  const scope: ParentNode = (from as HTMLInputElement).form ?? from.closest('[role="dialog"]') ?? document;
  const fields = Array.from(scope.querySelectorAll<HTMLElement>('input, textarea, [contenteditable]'));
  const i = fields.indexOf(from);
  if (i < 0) return null;
  for (const el of fields.slice(i + 1)) {
    if (isTextEntry(el) && el.tabIndex >= 0 && isShown(el)) return el;
  }
  return null;
}

/**
 * The return key, by `enterkeyhint` on a single-line field:
 * - `next`: focus the next field (close the keyboard if there is none: never a submit);
 * - `done`: close the keyboard without submitting (a form that goes on past its text fields,
 *   or one that must never be sent by a stray Return, such as Delete account);
 * - `search` outside a form (a filter that updates as you type): close the keyboard;
 * - anything else (`go`, `send`, `search` in a form, none): the browser's default, which submits.
 * Returns true when it handled the key.
 */
export function handleEnterKey(e: KeyboardEvent): boolean {
  if (e.key !== 'Enter' || e.defaultPrevented || e.isComposing) return false;
  if (e.shiftKey || e.altKey || e.ctrlKey || e.metaKey) return false;
  const el = e.target;
  if (!(el instanceof HTMLInputElement)) return false;
  const hint = el.getAttribute('enterkeyhint');
  // A search box outside a form filters as you type: its search key just closes the keyboard.
  const closes = hint === 'done' || (hint === 'search' && !el.form);
  if (!closes && hint !== 'next') return false;
  e.preventDefault();
  const next = hint === 'next' ? nextTextField(el) : null;
  if (next) next.focus();
  else el.blur();
  return true;
}

/** Keyboard attributes a field of this type wants unless it says otherwise (TextField). */
export function keyboardDefaults(
  type: string | null | undefined,
  autocomplete: string | null | undefined
): Record<string, string | boolean> {
  const ac = (autocomplete ?? '').trim().split(/\s+/).pop() ?? '';
  if (type === 'email' || ac === 'email' || ac === 'username') {
    return { inputmode: 'email', autocapitalize: 'none', autocorrect: 'off', spellcheck: false };
  }
  if (type === 'password') {
    return { autocapitalize: 'none', autocorrect: 'off', spellcheck: false };
  }
  if (ac === 'name' || ac === 'given-name' || ac === 'family-name') {
    return { autocapitalize: 'words', autocorrect: 'off', spellcheck: false };
  }
  if (ac === 'one-time-code') {
    return { inputmode: 'numeric', pattern: '[0-9]*', autocorrect: 'off', spellcheck: false };
  }
  return {};
}

/** The number pad (no return key) gets the prev / next / Done bar; nothing else does. */
export function wantsAccessoryBar(el: Element | null): boolean {
  if (!isTextEntry(el)) return false;
  const pref = el.dataset.keyboardAccessory;
  if (pref === 'off') return false;
  if (pref === 'on') return true;
  if (el.enterKeyHint === 'send') return false;
  const mode = el.inputMode;
  return mode === 'numeric' || mode === 'decimal' || mode === 'tel' || (el as HTMLInputElement).type === 'tel';
}

/** Set `--keyboard-inset` and `keyboard-open` on <html>. */
export function applyKeyboardInset(px: number, root: HTMLElement = document.documentElement): void {
  const inset = Math.max(0, Math.round(px));
  root.style.setProperty('--keyboard-inset', `${inset}px`);
  // iPad with a hardware keyboard still reports the shortcut bar (~55px): lift the page by it,
  // but it covers no tab bar.
  root.classList.toggle('keyboard-open', inset >= MIN_KEYBOARD_PX);
}

function currentInset(): number {
  return parseFloat(getComputedStyle(document.documentElement).getPropertyValue('--keyboard-inset')) || 0;
}

/** Scroll the focused field into view if the keyboard (or the screen edge) hides it. */
export function revealFocusedField(): void {
  const el = document.activeElement;
  if (!isTextEntry(el)) return;
  const rect = el.getBoundingClientRect();
  const visibleBottom = window.innerHeight - currentInset();
  if (rect.bottom <= visibleBottom - 8 && rect.top >= 0) return;
  const smooth = !window.matchMedia?.('(prefers-reduced-motion: reduce)').matches;
  el.scrollIntoView({ block: 'nearest', behavior: smooth ? 'smooth' : 'auto' });
}

/**
 * Svelte attachment (`{@attach dismissKeyboardOnDrag}`): dragging this scroller closes the keyboard (UIScrollView's
 * keyboardDismissMode = .onDrag), as in Messages. For the Coach transcript.
 */
export function dismissKeyboardOnDrag(node: HTMLElement) {
  let startY: number | null = null;
  const onStart = (e: TouchEvent) => {
    startY = e.touches.length === 1 ? e.touches[0].clientY : null;
  };
  const onMove = (e: TouchEvent) => {
    if (startY == null || e.touches.length !== 1) return;
    if (Math.abs(e.touches[0].clientY - startY) < 24) return;
    startY = null;
    const active = document.activeElement;
    if (isTextEntry(active) && !node.contains(active)) active.blur();
  };
  node.addEventListener('touchstart', onStart, { passive: true });
  node.addEventListener('touchmove', onMove, { passive: true });
  return () => {
    node.removeEventListener('touchstart', onStart);
    node.removeEventListener('touchmove', onMove);
  };
}

type KeyboardPluginApi = typeof import('@capacitor/keyboard').Keyboard;

/** Install the listeners. Call once, from the root layout. Returns a cleanup function. */
export function initKeyboard(): () => void {
  const cleanups: Array<() => void> = [];
  const on = <K extends keyof DocumentEventMap>(
    type: K,
    fn: (e: DocumentEventMap[K]) => void,
    opts?: AddEventListenerOptions
  ) => {
    document.addEventListener(type, fn, opts);
    cleanups.push(() => document.removeEventListener(type, fn, opts));
  };

  const native = Capacitor.isNativePlatform();
  const touch = native || !!window.matchMedia?.('(pointer: coarse)').matches;

  // Return = next field / close the keyboard. Only for on-screen keyboards: with a hardware
  // keyboard on a desktop, Enter keeps submitting the form as it always has.
  if (touch) on('keydown', (e) => void handleEnterKey(e));

  // Tap outside a field: close the keyboard. A tap, not a drag: scrolling a form keeps it open.
  let tap: { x: number; y: number; t: number } | null = null;
  on('touchstart', (e) => {
    const t = e.touches[0];
    tap = e.touches.length === 1 && t ? { x: t.clientX, y: t.clientY, t: Date.now() } : null;
  }, { passive: true, capture: true });
  on('touchend', (e) => {
    const start = tap;
    tap = null;
    const t = e.changedTouches[0];
    if (!start || !t) return;
    if (Math.hypot(t.clientX - start.x, t.clientY - start.y) > 10 || Date.now() - start.t > 600) return;
    const active = document.activeElement;
    if (shouldDismissOnTap(e.target, active)) (active as HTMLElement).blur();
  }, { passive: true, capture: true });

  // Moving to another field with the keyboard already up (Next, or a tap): keep it in view.
  on('focusin', (e) => {
    if (!document.documentElement.classList.contains('keyboard-open') || !isTextEntry(e.target as Element)) return;
    requestAnimationFrame(() => revealFocusedField());
  });

  if (native) {
    const meta = document.querySelector<HTMLMetaElement>('meta[name="viewport"]');
    if (meta) meta.content = nativeViewportContent(meta.content);
    document.documentElement.classList.add('native-keyboard');

    let disposed = false;
    import('@capacitor/keyboard')
      .then(async ({ Keyboard }) => {
        if (disposed) return;
        const handles = await Promise.all([
          Keyboard.addListener('keyboardWillShow', ({ keyboardHeight }) => applyKeyboardInset(keyboardHeight)),
          Keyboard.addListener('keyboardDidShow', ({ keyboardHeight }) => {
            applyKeyboardInset(keyboardHeight);
            revealFocusedField();
          }),
          Keyboard.addListener('keyboardWillHide', () => applyKeyboardInset(0))
        ]);
        cleanups.push(() => handles.forEach((h) => void h.remove()));
        if (disposed) {
          handles.forEach((h) => void h.remove());
          return;
        }
        installAccessoryBar(Keyboard, on);
      })
      .catch(() => {
        /* plugin missing from this build: the keyboard just overlays the page */
      });
    cleanups.push(() => {
      disposed = true;
    });
  } else if (window.visualViewport && touch) {
    const vv = window.visualViewport;
    let frame = 0;
    let wasOpen = false;
    const update = () => {
      frame = 0;
      const inset = keyboardInsetFromViewport(window.innerHeight, vv);
      applyKeyboardInset(inset);
      if (inset > 0 && !wasOpen) revealFocusedField();
      wasOpen = inset > 0;
    };
    const schedule = () => {
      if (!frame) frame = requestAnimationFrame(update);
    };
    vv.addEventListener('resize', schedule);
    vv.addEventListener('scroll', schedule);
    cleanups.push(() => {
      vv.removeEventListener('resize', schedule);
      vv.removeEventListener('scroll', schedule);
      if (frame) cancelAnimationFrame(frame);
    });
  }

  return () => {
    cleanups.forEach((fn) => fn());
    applyKeyboardInset(0);
  };
}

/**
 * Show the prev / next / Done bar only where wantsAccessoryBar says. Set on touchstart, which
 * comes before iOS focuses the field and builds its keyboard, so the bar is right the first
 * time; focusin covers fields focused from script.
 */
function installAccessoryBar(
  Keyboard: KeyboardPluginApi,
  on: <K extends keyof DocumentEventMap>(type: K, fn: (e: DocumentEventMap[K]) => void, opts?: AddEventListenerOptions) => void
) {
  let visible = false; // the plugin hides the bar when it loads
  const sync = (el: EventTarget | null) => {
    if (!(el instanceof Element)) return;
    const field = el.closest('input, textarea, [contenteditable]');
    if (!isTextEntry(field)) return;
    const want = wantsAccessoryBar(field);
    if (want === visible) return;
    visible = want;
    void Keyboard.setAccessoryBarVisible({ isVisible: want }).catch(() => {});
  };
  on('touchstart', (e) => sync(e.target), { passive: true, capture: true });
  on('focusin', (e) => sync(e.target));
}
