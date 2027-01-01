import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { flushSync, mount, unmount } from 'svelte';
import PlanWeekStrip from './PlanWeekStrip.svelte';

// Wednesday 30 Dec 2026; weeks run Sunday → Saturday (WEEK_STARTS_ON = 0).
const TODAY = '2026-12-30';

let mounted: ReturnType<typeof mount>[] = [];

function render(initial = TODAY) {
  const props = $state({ selectedIso: initial, todayIso: TODAY, onselect: (iso: string) => {} });
  const onselect = vi.fn((iso: string) => {
    props.selectedIso = iso;
  });
  props.onselect = onselect;
  const target = document.createElement('div');
  document.body.appendChild(target);
  mounted.push(mount(PlanWeekStrip, { target, props }));
  flushSync();
  const q = (sel: string) => target.querySelector<HTMLElement>(sel);
  const button = (label: string) => q(`button[aria-label="${label}"]`);
  return {
    target,
    props,
    onselect,
    button,
    days: () => [...target.querySelectorAll<HTMLElement>('[role="tab"]')].map((b) => b.getAttribute('aria-label')),
    selectedDay: () => q('[role="tab"][aria-selected="true"]')?.getAttribute('aria-label'),
    strip: () => q('[role="tablist"]')!,
    weekLabel: () => q('button[aria-haspopup="dialog"]')!
  };
}

function pointer(el: HTMLElement, type: string, x: number, y: number) {
  const Ctor = (globalThis.PointerEvent ?? MouseEvent) as typeof MouseEvent;
  const e = new Ctor(type, { bubbles: true, clientX: x, clientY: y, button: 0 });
  el.dispatchEvent(e);
  flushSync();
}

function swipe(el: HTMLElement, dx: number, dy = 0) {
  pointer(el, 'pointerdown', 200, 100);
  pointer(el, 'pointerup', 200 + dx, 100 + dy);
}

beforeEach(() => {
  vi.useFakeTimers({ toFake: ['Date'] });
  vi.setSystemTime(new Date(2026, 11, 30, 9));
});

afterEach(() => {
  mounted.forEach((m) => unmount(m));
  mounted = [];
  document.body.innerHTML = '';
  vi.useRealTimers();
});

describe('PlanWeekStrip', () => {
  it('shows the selected week with its range label', () => {
    const v = render();
    expect(v.days()[0]).toBe('Sunday 27 December');
    expect(v.days()[6]).toBe('Saturday 2 January');
    expect(v.weekLabel().textContent).toContain('Dec 27 – Jan 2');
    expect(v.strip().getAttribute('aria-label')).toBe('Week of Dec 27 – Jan 2');
    expect(v.target.querySelector('[aria-live="polite"]')?.textContent).toBe('Showing Dec 27 – Jan 2');
  });

  it('previous / next move a week and keep the weekday', () => {
    const v = render();
    v.button('Previous week')!.click();
    flushSync();
    expect(v.onselect).toHaveBeenLastCalledWith('2026-12-23');
    expect(v.days()[0]).toBe('Sunday 20 December');
    expect(v.selectedDay()).toBe('Wednesday 23 December');

    v.button('Next week')!.click();
    v.button('Next week')!.click();
    flushSync();
    expect(v.onselect).toHaveBeenLastCalledWith('2027-01-06');
    expect(v.weekLabel().textContent).toContain('Jan 3 – 9');
    expect(v.selectedDay()).toBe('Wednesday 6 January');
  });

  it('a sideways swipe moves a week; short or vertical drags do not', () => {
    const v = render();
    swipe(v.strip(), -80); // finger left → next week
    expect(v.props.selectedIso).toBe('2027-01-06');
    swipe(v.strip(), 80); // finger right → previous week
    expect(v.props.selectedIso).toBe(TODAY);

    swipe(v.strip(), -30); // too short
    swipe(v.strip(), -60, 120); // mostly vertical (scrolling)
    expect(v.onselect).toHaveBeenCalledTimes(2);
  });

  it('a swipe ending on a day does not also select that day', () => {
    const v = render();
    const tab = (i: number) => v.target.querySelectorAll<HTMLElement>('[role="tab"]')[i];
    pointer(tab(1), 'pointerdown', 200, 100);
    pointer(tab(1), 'pointerup', 100, 100);
    tab(1).click(); // the click a mouse drag sends after pointerup (now on the new week's day)
    flushSync();
    expect(v.onselect).toHaveBeenCalledTimes(1);
    expect(v.props.selectedIso).toBe('2027-01-06');
    // Ordinary taps still work afterwards.
    pointer(tab(2), 'pointerdown', 150, 100);
    pointer(tab(2), 'pointerup', 152, 101);
    tab(2).click();
    flushSync();
    expect(v.props.selectedIso).toBe('2027-01-05');
  });

  it('Today shows only away from this week and jumps back', () => {
    const v = render();
    expect(v.button('Go to today')).toBeNull();
    v.button('Next week')!.click();
    v.button('Next week')!.click();
    flushSync();
    v.button('Go to today')!.click();
    flushSync();
    expect(v.props.selectedIso).toBe(TODAY);
    expect(v.button('Go to today')).toBeNull();
  });

  it('picking a day in the label calendar selects that day and its week', () => {
    const v = render();
    v.weekLabel().click();
    flushSync();
    // The calendar opens on December 2026; go to January and pick the 20th.
    (document.querySelector('button[aria-label="Next month"]') as HTMLElement).click();
    flushSync();
    const jan20 = [...document.querySelectorAll<HTMLButtonElement>('[role="dialog"] button')].find(
      (b) => b.textContent?.trim() === '20' && !b.className.includes('opacity')
    );
    jan20!.click();
    flushSync();
    expect(v.props.selectedIso).toBe('2027-01-20');
    expect(v.days()[0]).toBe('Sunday 17 January');
    expect(v.weekLabel().textContent).toContain('Jan 17 – 23');
  });

  it('adds the year for a week outside this year', () => {
    const v = render('2025-06-11');
    expect(v.weekLabel().textContent).toContain('Jun 8 – 14, 2025');
  });
});
