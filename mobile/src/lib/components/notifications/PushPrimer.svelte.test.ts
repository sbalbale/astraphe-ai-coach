import { afterEach, describe, expect, it, vi } from 'vitest';
import { flushSync, mount, unmount } from 'svelte';
import PushPrimer from './PushPrimer.svelte';

// jsdom has no Web Animations API; Svelte transitions (the modal's fade/slide) call it.
if (!Element.prototype.animate) {
  Element.prototype.animate = function () {
    const a = { onfinish: null as null | (() => void), cancel() {}, finish() {}, currentTime: 0, play() {}, pause() {} };
    queueMicrotask(() => a.onfinish?.());
    return a as unknown as Animation;
  };
}

let mounted: ReturnType<typeof mount>[] = [];

function render(props: Record<string, unknown>) {
  const target = document.createElement('div');
  document.body.appendChild(target);
  mounted.push(mount(PushPrimer, { target, props: props as any }));
  flushSync();
  return target;
}

function button(el: HTMLElement, label: string): HTMLButtonElement {
  const b = [...el.querySelectorAll('button')].find((x) => x.textContent?.trim() === label);
  if (!b) throw new Error(`no button ${label}`);
  return b as HTMLButtonElement;
}

afterEach(() => {
  mounted.forEach((m) => unmount(m));
  mounted = [];
  document.body.innerHTML = '';
});

describe('PushPrimer', () => {
  it('renders nothing when hidden', () => {
    const el = render({ show: false, onenable: vi.fn(), ondismiss: vi.fn() });
    expect(el.querySelector('[data-testid="push-primer"]')).toBeNull();
  });

  it('explains what notifications are for and where to change them', () => {
    const el = render({ show: true, onenable: vi.fn(), ondismiss: vi.fn() });
    const text = el.textContent ?? '';
    expect(el.querySelector('[role="dialog"]')).not.toBeNull();
    expect(text).toContain('Turn on notifications?');
    expect(text).toContain('coach replied');
    expect(text).toContain('Profile → Notifications');
    expect(text).toContain('quiet hours');
  });

  it('"Turn on notifications" and "Not now" call their handlers', () => {
    const onenable = vi.fn();
    const ondismiss = vi.fn();
    const el = render({ show: true, onenable, ondismiss });
    button(el, 'Turn on notifications').click();
    expect(onenable).toHaveBeenCalledTimes(1);
    button(el, 'Not now').click();
    expect(ondismiss).toHaveBeenCalledTimes(1);
  });

  it('disables both buttons while turning on', () => {
    const el = render({ show: true, busy: true, onenable: vi.fn(), ondismiss: vi.fn() });
    expect(button(el, 'Turning on…').disabled).toBe(true);
    expect(button(el, 'Not now').disabled).toBe(true);
  });
});
