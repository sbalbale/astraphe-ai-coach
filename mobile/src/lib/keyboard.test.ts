import { afterEach, describe, expect, it, vi } from 'vitest';
import {
  MIN_KEYBOARD_PX,
  applyKeyboardInset,
  dismissKeyboardOnDrag,
  handleEnterKey,
  initKeyboard,
  isTextEntry,
  keyboardDefaults,
  keyboardInsetFromViewport,
  nativeViewportContent,
  nextTextField,
  shouldDismissOnTap,
  wantsAccessoryBar
} from './keyboard';

function html(markup: string): HTMLElement {
  document.body.innerHTML = markup;
  return document.body;
}

function enter(el: HTMLElement, init: KeyboardEventInit = {}): { handled: boolean; event: KeyboardEvent } {
  const event = new KeyboardEvent('keydown', { key: 'Enter', bubbles: true, cancelable: true, ...init });
  Object.defineProperty(event, 'target', { value: el });
  return { handled: handleEnterKey(event), event };
}

afterEach(() => {
  document.body.innerHTML = '';
  document.documentElement.removeAttribute('style');
  document.documentElement.className = '';
});

describe('isTextEntry', () => {
  it('counts text-like inputs, textareas and contenteditable', () => {
    html(`
      <input id="t"><input id="e" type="email"><input id="n" type="number"><input id="s" type="search">
      <textarea id="ta"></textarea><div id="ce" contenteditable="true"></div>
    `);
    for (const id of ['t', 'e', 'n', 's', 'ta']) expect(isTextEntry(document.getElementById(id))).toBe(true);
  });

  it('skips controls that bring up no keyboard, and read-only or disabled fields', () => {
    html(`
      <input id="c" type="checkbox"><input id="r" type="radio"><input id="f" type="file">
      <input id="ro" readonly><input id="d" disabled><textarea id="tad" disabled></textarea><button id="b"></button>
    `);
    for (const id of ['c', 'r', 'f', 'ro', 'd', 'tad', 'b']) expect(isTextEntry(document.getElementById(id))).toBe(false);
    expect(isTextEntry(null)).toBe(false);
  });
});

describe('keyboardInsetFromViewport', () => {
  it('is the part of the layout viewport the keyboard covers', () => {
    expect(keyboardInsetFromViewport(874, { height: 538, offsetTop: 0 })).toBe(336);
  });

  it('allows for a visual viewport the browser has panned down', () => {
    expect(keyboardInsetFromViewport(874, { height: 538, offsetTop: 120 })).toBe(216);
  });

  it('ignores a pinch-zoomed visual viewport', () => {
    expect(keyboardInsetFromViewport(800, { height: 400, offsetTop: 0, scale: 2 })).toBe(0);
    expect(keyboardInsetFromViewport(874, { height: 538, offsetTop: 0, scale: 1 })).toBe(336);
  });

  it('ignores small gaps (browser toolbars), so the tab bar does not flicker', () => {
    expect(keyboardInsetFromViewport(874, { height: 874 - MIN_KEYBOARD_PX + 1, offsetTop: 0 })).toBe(0);
    expect(keyboardInsetFromViewport(874, { height: 874, offsetTop: 0 })).toBe(0);
  });
});

describe('nativeViewportContent', () => {
  it('adds maximum-scale=1 and keeps the rest', () => {
    expect(nativeViewportContent('width=device-width, initial-scale=1, viewport-fit=cover')).toBe(
      'width=device-width, initial-scale=1, viewport-fit=cover, maximum-scale=1'
    );
  });

  it('is idempotent and replaces another maximum-scale', () => {
    const once = nativeViewportContent('width=device-width, maximum-scale=5');
    expect(once).toBe('width=device-width, maximum-scale=1');
    expect(nativeViewportContent(once)).toBe(once);
  });
});

describe('shouldDismissOnTap', () => {
  it('closes the keyboard for a tap on plain content', () => {
    html('<textarea id="f"></textarea><p id="p">Reply text</p>');
    expect(shouldDismissOnTap(document.getElementById('p'), document.getElementById('f'))).toBe(true);
  });

  it('keeps it open for taps on fields, controls and the field itself', () => {
    html(`
      <textarea id="f"></textarea>
      <button id="send"><svg><path id="icon"></path></svg></button>
      <label id="l">Name</label><a id="a" href="/x">x</a>
      <div role="button" id="rb"></div><div data-keep-keyboard><span id="keep"></span></div>
      <input id="other">
    `);
    const f = document.getElementById('f');
    for (const id of ['send', 'icon', 'l', 'a', 'rb', 'keep', 'other', 'f']) {
      expect(shouldDismissOnTap(document.getElementById(id), f)).toBe(false);
    }
  });

  it('does nothing when no field is focused', () => {
    html('<button id="b"></button><p id="p"></p>');
    expect(shouldDismissOnTap(document.getElementById('p'), document.getElementById('b'))).toBe(false);
    expect(shouldDismissOnTap(document.getElementById('p'), null)).toBe(false);
  });
});

describe('nextTextField', () => {
  it('moves through the fields of the same form, skipping ones that take no typing', () => {
    html(`
      <form id="f1">
        <input id="a"><input id="cb" type="checkbox"><input id="ro" readonly><input id="h" hidden>
        <input id="b"><textarea id="c"></textarea>
      </form>
      <form><input id="z"></form>
    `);
    const get = (id: string) => document.getElementById(id) as HTMLElement;
    expect(nextTextField(get('a'))).toBe(get('b'));
    expect(nextTextField(get('b'))).toBe(get('c'));
    expect(nextTextField(get('c'))).toBeNull();
  });

  it('uses the dialog as the scope outside a form', () => {
    html('<input id="out"><div role="dialog"><input id="a"><input id="b"></div><input id="after">');
    expect(nextTextField(document.getElementById('a') as HTMLElement)).toBe(document.getElementById('b'));
    expect(nextTextField(document.getElementById('b') as HTMLElement)).toBeNull();
  });
});

describe('handleEnterKey', () => {
  it('next: focuses the next field instead of submitting', () => {
    html('<form><input id="a" enterkeyhint="next"><input id="b"></form>');
    const { handled, event } = enter(document.getElementById('a') as HTMLElement);
    expect(handled).toBe(true);
    expect(event.defaultPrevented).toBe(true);
    expect(document.activeElement?.id).toBe('b');
  });

  it('next with nothing after it closes the keyboard and never submits', () => {
    html('<form><input id="a" enterkeyhint="next"></form>');
    const a = document.getElementById('a') as HTMLInputElement;
    a.focus();
    const { handled, event } = enter(a);
    expect(handled).toBe(true);
    expect(event.defaultPrevented).toBe(true);
    expect(document.activeElement).not.toBe(a);
  });

  it('done: closes the keyboard without submitting', () => {
    html('<form><input id="a" type="password" enterkeyhint="done"><input id="b"></form>');
    const a = document.getElementById('a') as HTMLInputElement;
    a.focus();
    const { handled, event } = enter(a);
    expect(handled).toBe(true);
    expect(event.defaultPrevented).toBe(true);
    expect(document.activeElement).not.toBe(a);
  });

  it('search outside a form closes the keyboard; inside a form it submits as usual', () => {
    html('<input id="filter" type="search" enterkeyhint="search"><form><input id="q" enterkeyhint="search"></form>');
    expect(enter(document.getElementById('filter') as HTMLElement).handled).toBe(true);
    const { handled, event } = enter(document.getElementById('q') as HTMLElement);
    expect(handled).toBe(false);
    expect(event.defaultPrevented).toBe(false);
  });

  it('leaves go / send / no hint, textareas, modified keys and IME composition alone', () => {
    html(`
      <form><input id="go" enterkeyhint="go"><input id="plain"><textarea id="ta" enterkeyhint="next"></textarea>
      <input id="n" enterkeyhint="next"><input id="m"></form>
    `);
    const get = (id: string) => document.getElementById(id) as HTMLElement;
    expect(enter(get('go')).handled).toBe(false);
    expect(enter(get('plain')).handled).toBe(false);
    expect(enter(get('ta')).handled).toBe(false);
    expect(enter(get('n'), { shiftKey: true }).handled).toBe(false);
    expect(enter(get('n'), { isComposing: true }).handled).toBe(false);
    expect(enter(get('n'), { key: 'a' }).handled).toBe(false);
  });

  it('leaves a key the field already handled', () => {
    html('<form><input id="a" enterkeyhint="next"><input id="b"></form>');
    const a = document.getElementById('a') as HTMLElement;
    const event = new KeyboardEvent('keydown', { key: 'Enter', cancelable: true });
    Object.defineProperty(event, 'target', { value: a });
    event.preventDefault();
    expect(handleEnterKey(event)).toBe(false);
  });
});

describe('keyboardDefaults', () => {
  it('email and username: email keyboard, no capitals, no autocorrect', () => {
    const want = { inputmode: 'email', autocapitalize: 'none', autocorrect: 'off', spellcheck: false };
    expect(keyboardDefaults('email', 'email')).toEqual(want);
    expect(keyboardDefaults('text', 'username')).toEqual(want);
    expect(keyboardDefaults('email', 'section-login username')).toEqual(want);
  });

  it('password: no capitals or autocorrect', () => {
    expect(keyboardDefaults('password', 'new-password')).toEqual({ autocapitalize: 'none', autocorrect: 'off', spellcheck: false });
  });

  it('names: capital per word', () => {
    expect(keyboardDefaults('text', 'name')).toMatchObject({ autocapitalize: 'words' });
  });

  it('one-time codes: number pad', () => {
    expect(keyboardDefaults('text', 'one-time-code')).toMatchObject({ inputmode: 'numeric', pattern: '[0-9]*' });
  });

  it('anything else: nothing', () => {
    expect(keyboardDefaults('text', 'off')).toEqual({});
    expect(keyboardDefaults(undefined, undefined)).toEqual({});
  });
});

describe('wantsAccessoryBar', () => {
  it('shows the Done bar above the number pad, which has no return key', () => {
    html('<input id="n" inputmode="numeric"><input id="d" type="number" inputmode="decimal"><input id="t" type="tel">');
    for (const id of ['n', 'd', 't']) expect(wantsAccessoryBar(document.getElementById(id))).toBe(true);
  });

  it('hides it for text keyboards and the chat composer', () => {
    html(`
      <input id="e" type="email"><textarea id="chat" enterkeyhint="send" inputmode="text"></textarea>
      <input id="off" inputmode="numeric" data-keyboard-accessory="off"><input id="on" data-keyboard-accessory="on">
    `);
    expect(wantsAccessoryBar(document.getElementById('e'))).toBe(false);
    expect(wantsAccessoryBar(document.getElementById('chat'))).toBe(false);
    expect(wantsAccessoryBar(document.getElementById('off'))).toBe(false);
    expect(wantsAccessoryBar(document.getElementById('on'))).toBe(true);
    expect(wantsAccessoryBar(null)).toBe(false);
  });
});

describe('applyKeyboardInset', () => {
  it('sets the inset and the keyboard-open class, and clears them', () => {
    const root = document.documentElement;
    applyKeyboardInset(336.4);
    expect(root.style.getPropertyValue('--keyboard-inset')).toBe('336px');
    expect(root.classList.contains('keyboard-open')).toBe(true);
    applyKeyboardInset(55); // iPad shortcut bar over a hardware keyboard
    expect(root.style.getPropertyValue('--keyboard-inset')).toBe('55px');
    expect(root.classList.contains('keyboard-open')).toBe(false);
    applyKeyboardInset(-5);
    expect(root.style.getPropertyValue('--keyboard-inset')).toBe('0px');
    expect(root.classList.contains('keyboard-open')).toBe(false);
  });
});

describe('dismissKeyboardOnDrag', () => {
  function touch(node: HTMLElement, type: string, y: number) {
    const e = new Event(type, { bubbles: true }) as TouchEvent;
    Object.defineProperty(e, 'touches', { value: [{ clientY: y }] });
    node.dispatchEvent(e);
  }

  it('closes the keyboard when the transcript is dragged, not on a small wobble', () => {
    html('<div id="list"></div><textarea id="composer"></textarea>');
    const list = document.getElementById('list') as HTMLElement;
    const composer = document.getElementById('composer') as HTMLTextAreaElement;
    const cleanup = dismissKeyboardOnDrag(list);
    composer.focus();
    touch(list, 'touchstart', 300);
    touch(list, 'touchmove', 310);
    expect(document.activeElement).toBe(composer);
    touch(list, 'touchmove', 340);
    expect(document.activeElement).not.toBe(composer);
    cleanup();
  });
});

describe('initKeyboard (browser)', () => {
  const coarse = () => vi.stubGlobal('matchMedia', (q: string) => ({ matches: q.includes('coarse') }));
  afterEach(() => vi.unstubAllGlobals());

  it('leaves Enter alone on a desktop with a hardware keyboard', () => {
    vi.stubGlobal('matchMedia', () => ({ matches: false }));
    html('<form><input id="a" enterkeyhint="next"><input id="b"></form>');
    const cleanup = initKeyboard();
    const a = document.getElementById('a') as HTMLInputElement;
    a.focus();
    a.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true, cancelable: true }));
    expect(document.activeElement?.id).toBe('a');
    cleanup();
  });

  it('moves the focus on Return in a next field and cleans up after itself', () => {
    coarse();
    html('<form><input id="a" enterkeyhint="next"><input id="b"></form>');
    const cleanup = initKeyboard();
    const a = document.getElementById('a') as HTMLInputElement;
    a.focus();
    a.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true, cancelable: true }));
    expect(document.activeElement?.id).toBe('b');
    cleanup();
    a.focus();
    a.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true, cancelable: true }));
    expect(document.activeElement?.id).toBe('a');
  });

  it('closes the keyboard on a tap outside any field', () => {
    html('<textarea id="f"></textarea><p id="p">text</p>');
    const cleanup = initKeyboard();
    const f = document.getElementById('f') as HTMLTextAreaElement;
    const p = document.getElementById('p') as HTMLElement;
    f.focus();
    const fire = (type: string) => {
      const e = new Event(type, { bubbles: true }) as TouchEvent;
      Object.defineProperty(e, 'touches', { value: type === 'touchstart' ? [{ clientX: 10, clientY: 10 }] : [] });
      Object.defineProperty(e, 'changedTouches', { value: [{ clientX: 12, clientY: 11 }] });
      p.dispatchEvent(e);
    };
    fire('touchstart');
    fire('touchend');
    expect(document.activeElement).not.toBe(f);
    cleanup();
  });

  it('follows the visual viewport on a touch screen', () => {
    const listeners: Record<string, () => void> = {};
    const vv = { height: 874, offsetTop: 0, addEventListener: (t: string, fn: () => void) => (listeners[t] = fn), removeEventListener: vi.fn() };
    vi.stubGlobal('visualViewport', vv);
    vi.stubGlobal('matchMedia', (q: string) => ({ matches: q.includes('coarse') }));
    vi.stubGlobal('requestAnimationFrame', (fn: FrameRequestCallback) => { fn(0); return 1; });
    Object.defineProperty(window, 'innerHeight', { value: 874, configurable: true });
    const cleanup = initKeyboard();
    vv.height = 538;
    listeners.resize();
    expect(document.documentElement.style.getPropertyValue('--keyboard-inset')).toBe('336px');
    expect(document.documentElement.classList.contains('keyboard-open')).toBe(true);
    cleanup();
    expect(vv.removeEventListener).toHaveBeenCalled();
    expect(document.documentElement.classList.contains('keyboard-open')).toBe(false);
    vi.unstubAllGlobals();
  });
});
