import { afterEach, describe, expect, it, vi } from 'vitest';

const gotoMock = vi.fn();
vi.mock('$app/navigation', () => ({ goto: (...args: unknown[]) => gotoMock(...args) }));
vi.mock('$app/paths', () => ({ resolve: (p: string) => p }));

import { installInAppLinkInterceptor, navTo } from './nav';

afterEach(() => {
  gotoMock.mockClear();
});

describe('navTo', () => {
  it('calls goto with resolved path and nav options', () => {
    navTo('/dashboard');
    expect(gotoMock).toHaveBeenCalledWith('/dashboard', { keepFocus: true, noScroll: true });
  });

  it('refuses Capacitor internal paths', () => {
    navTo('/%5Fcapacitor_file_/x');
    navTo('/_Capacitor_file_/x');
    expect(gotoMock).not.toHaveBeenCalled();
  });
});

describe('installInAppLinkInterceptor', () => {
  function makeAnchorClickEvent(href: string, opts: Partial<MouseEvent> = {}) {
    const anchor = document.createElement('a');
    anchor.setAttribute('href', href);
    document.body.appendChild(anchor);
    const event = new MouseEvent('click', { bubbles: true, cancelable: true, button: opts.button ?? 0 });
    Object.defineProperty(event, 'target', { value: anchor, configurable: true });
    return { anchor, event };
  }

  it('intercepts a same-origin link click and calls goto', () => {
    const uninstall = installInAppLinkInterceptor();
    const { anchor, event } = makeAnchorClickEvent('/settings');
    anchor.dispatchEvent(event);
    expect(gotoMock).toHaveBeenCalled();
    uninstall();
    anchor.remove();
  });

  it.each(['/_capacitor_file_/private/db.sqlite', '/_CAPACITOR_FILE_/x', '/%5Fcapacitor_file_/x', '/a/../_capacitor_file_/x'])(
    'blocks same-origin links into Capacitor internals (%s)',
    (href) => {
      const uninstall = installInAppLinkInterceptor();
      const { anchor, event } = makeAnchorClickEvent(href);
      anchor.dispatchEvent(event);
      expect(gotoMock).not.toHaveBeenCalled();
      expect(event.defaultPrevented).toBe(true);
      uninstall();
      anchor.remove();
    }
  );

  it('ignores clicks with modifier keys / non-left button', () => {
    const uninstall = installInAppLinkInterceptor();
    const anchor = document.createElement('a');
    anchor.setAttribute('href', '/settings');
    document.body.appendChild(anchor);
    const event = new MouseEvent('click', { bubbles: true, cancelable: true, button: 1 });
    anchor.dispatchEvent(event);
    expect(gotoMock).not.toHaveBeenCalled();
    uninstall();
    anchor.remove();
  });

  it('ignores anchors with a download attribute', () => {
    const uninstall = installInAppLinkInterceptor();
    const anchor = document.createElement('a');
    anchor.setAttribute('href', '/file.pdf');
    anchor.setAttribute('download', '');
    document.body.appendChild(anchor);
    const event = new MouseEvent('click', { bubbles: true, cancelable: true, button: 0 });
    anchor.dispatchEvent(event);
    expect(gotoMock).not.toHaveBeenCalled();
    uninstall();
    anchor.remove();
  });

  it('ignores hash/auth/mailto/tel/javascript links', () => {
    const uninstall = installInAppLinkInterceptor();
    for (const href of ['#section', '/auth/callback', 'mailto:a@b.com', 'tel:12345', 'javascript:void(0)']) {
      const { anchor, event } = makeAnchorClickEvent(href);
      anchor.dispatchEvent(event);
      anchor.remove();
    }
    expect(gotoMock).not.toHaveBeenCalled();
    uninstall();
  });

  it('ignores cross-origin links', () => {
    const uninstall = installInAppLinkInterceptor();
    const { anchor, event } = makeAnchorClickEvent('https://external.example.com/x');
    anchor.dispatchEvent(event);
    expect(gotoMock).not.toHaveBeenCalled();
    uninstall();
    anchor.remove();
  });

  it('ignores clicks with no href attribute (delegated target has none)', () => {
    const uninstall = installInAppLinkInterceptor();
    const anchor = document.createElement('a');
    document.body.appendChild(anchor);
    const event = new MouseEvent('click', { bubbles: true, cancelable: true, button: 0 });
    Object.defineProperty(event, 'target', { value: anchor, configurable: true });
    anchor.dispatchEvent(event);
    expect(gotoMock).not.toHaveBeenCalled();
    uninstall();
    anchor.remove();
  });

  it('ignores clicks not on an anchor at all', () => {
    const uninstall = installInAppLinkInterceptor();
    const div = document.createElement('div');
    document.body.appendChild(div);
    const event = new MouseEvent('click', { bubbles: true, cancelable: true, button: 0 });
    div.dispatchEvent(event);
    expect(gotoMock).not.toHaveBeenCalled();
    uninstall();
    div.remove();
  });

  it('uninstall removes the listener', () => {
    const uninstall = installInAppLinkInterceptor();
    uninstall();
    const { anchor, event } = makeAnchorClickEvent('/settings');
    anchor.dispatchEvent(event);
    expect(gotoMock).not.toHaveBeenCalled();
    anchor.remove();
  });
});

import { backTo, gotoReplacing, isReplacing, previousEntryPath, recordHistoryEntry } from './nav';

describe('backTo', () => {
  function at(index: number) {
    history.replaceState({ 'sveltekit:history': index }, '');
  }
  afterEach(() => {
    sessionStorage.clear();
  });

  it('records each entry and finds the previous one', () => {
    at(3);
    recordHistoryEntry(new URL('https://a.test/profile'));
    at(4);
    recordHistoryEntry(new URL('https://a.test/profile/privacy?x=1'));
    expect(previousEntryPath()).toBe('/profile');
  });

  it('steps back when the previous entry is the target', () => {
    const back = vi.spyOn(history, 'back').mockImplementation(() => {});
    at(1);
    recordHistoryEntry(new URL('https://a.test/profile'));
    at(2);
    recordHistoryEntry(new URL('https://a.test/profile/privacy'));
    backTo('/profile');
    expect(back).toHaveBeenCalledOnce();
    expect(gotoMock).not.toHaveBeenCalled();
    back.mockRestore();
  });

  it('navigates in place when the previous entry is another page', () => {
    const back = vi.spyOn(history, 'back').mockImplementation(() => {});
    at(1);
    recordHistoryEntry(new URL('https://a.test/dashboard'));
    at(2);
    recordHistoryEntry(new URL('https://a.test/profile/privacy'));
    backTo('/profile');
    expect(back).not.toHaveBeenCalled();
    expect(gotoMock).toHaveBeenCalledWith('/profile', { keepFocus: true, noScroll: true, replaceState: true });
    backTo('/profile', { anyPrevious: true });
    expect(back).toHaveBeenCalledOnce();
    back.mockRestore();
  });

  it('navigates when nothing is known (deep link)', () => {
    at(7);
    backTo('/profile');
    expect(gotoMock).toHaveBeenCalledWith('/profile', { keepFocus: true, noScroll: true, replaceState: true });
  });
});

describe('gotoReplacing', () => {
  it('marks its URL as a replace while the navigation runs', async () => {
    let resolveGoto!: () => void;
    gotoMock.mockImplementationOnce(() => new Promise<void>((r) => (resolveGoto = r)));
    const done = gotoReplacing('/profile?x=1');
    expect(gotoMock).toHaveBeenCalledWith('/profile?x=1', { keepFocus: true, noScroll: true, replaceState: true });
    expect(isReplacing(new URL('/profile?x=1', location.href))).toBe(true);
    expect(isReplacing(new URL('/dashboard', location.href))).toBe(false);
    resolveGoto();
    await done;
    expect(isReplacing(new URL('/profile?x=1', location.href))).toBe(false);
  });
});
