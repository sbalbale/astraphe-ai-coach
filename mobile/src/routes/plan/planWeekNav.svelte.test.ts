import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { flushSync, mount, unmount } from 'svelte';
import { readable } from 'svelte/store';
import type { Workout } from '$lib/types/training';

// Phone Plan, Week view: moving between weeks updates the selection, the summary and the
// loaded range.

const rows = vi.hoisted(() => [] as Workout[]);
const planStoreMock = vi.hoisted(() => ({
  ensureRange: vi.fn(async (_start: string, _end: string): Promise<Workout[]> => []),
  covers: vi.fn(() => false),
  slice: vi.fn((start: string, end: string) => rows.filter((w) => w.date >= start && w.date <= end)),
  subscribe: vi.fn(() => () => {}),
  invalidate: vi.fn(),
  findSession: vi.fn(async () => null),
  reset: vi.fn()
}));
vi.mock('$lib/stores/planStore.svelte', () => ({ planStore: planStoreMock }));
vi.mock('$lib/stores/authStore.svelte', () => ({
  authStore: { premium: true, refreshUser: vi.fn().mockResolvedValue(undefined) }
}));
vi.mock('$lib/stores/athleteStore.svelte', () => ({ athleteStore: { profile: null } }));
vi.mock('$app/stores', () => ({ page: readable({ url: new URL('http://localhost/plan') }) }));
vi.mock('$app/navigation', () => ({ goto: vi.fn().mockResolvedValue(undefined) }));

import Page from './+page.svelte';
import { trainingStore } from '$lib/stores/trainingStore.svelte';
import { pageHeader } from '$lib/stores/pageHeader.svelte';

function workout(date: string, minutes: number, title = 'Endurance ride'): Workout {
  return {
    id: `w-${date}`,
    date,
    title,
    sport: 'bike',
    primary_zone: 'Z2',
    duration_minutes: minutes,
    projected_tss: 50,
    description: '',
    structure: []
  } as unknown as Workout;
}

let mounted: ReturnType<typeof mount>[] = [];

async function settle() {
  for (let i = 0; i < 8; i++) {
    await Promise.resolve();
    flushSync();
  }
}

async function render() {
  const target = document.createElement('div');
  document.body.appendChild(target);
  mounted.push(mount(Page, { target }));
  await settle();
  return target;
}

const requested = () => planStoreMock.ensureRange.mock.calls.map((c) => `${c[0]}..${c[1]}`);

beforeEach(() => {
  vi.useFakeTimers({ toFake: ['Date'] });
  vi.setSystemTime(new Date(2026, 11, 30, 9)); // Wed 30 Dec 2026
  rows.length = 0;
  rows.push(
    workout('2026-12-30', 60), // this week
    workout('2027-01-01', 90),
    workout('2027-01-06', 45) // next week
  );
  trainingStore.reset();
  trainingStore.selectedDate = '2026-12-30'; // SvelteDate keeps the real clock
});

afterEach(() => {
  mounted.forEach((m) => unmount(m));
  mounted = [];
  document.body.innerHTML = '';
  vi.useRealTimers();
  vi.clearAllMocks();
});

describe('Plan week navigation (phone)', () => {
  it('next week moves the selection, the summary and the day card', async () => {
    const t = await render();
    expect(pageHeader.eyebrow).toBe('2 sessions · 2h 30m');
    (t.querySelector('button[aria-label="Next week"]') as HTMLElement).click();
    await settle();
    expect(trainingStore.selectedDate).toBe('2027-01-06');
    expect(pageHeader.eyebrow).toBe('1 session · 0h 45m');
    expect(t.querySelector('[role="tab"][aria-selected="true"]')?.getAttribute('aria-label')).toBe('Wednesday 6 January');
    expect(t.querySelector('button[aria-label="Go to today"]')).not.toBeNull();
  });

  it('loads the month grid of a week in another month, without refetching the same range', async () => {
    const t = await render();
    expect(requested()).toEqual(expect.arrayContaining(['2026-11-29..2027-01-02']));
    const before = planStoreMock.ensureRange.mock.calls.length;

    // 27 Dec – 2 Jan → 3 – 9 Jan: the selected day is now in January, whose grid is loaded.
    (t.querySelector('button[aria-label="Next week"]') as HTMLElement).click();
    await settle();
    const after = requested().slice(before);
    expect(after).toEqual(['2026-12-27..2027-02-06']);

    // Another week inside January: same grid, no new request.
    (t.querySelector('button[aria-label="Next week"]') as HTMLElement).click();
    await settle();
    expect(planStoreMock.ensureRange.mock.calls.length).toBe(before + 1);
  });

  it('Go to today comes back to this week', async () => {
    const t = await render();
    (t.querySelector('button[aria-label="Previous week"]') as HTMLElement).click();
    (t.querySelector('button[aria-label="Previous week"]') as HTMLElement).click();
    await settle();
    expect(trainingStore.selectedDate).toBe('2026-12-16');
    (t.querySelector('button[aria-label="Go to today"]') as HTMLElement).click();
    await settle();
    expect(trainingStore.selectedDate).toBe('2026-12-30');
    expect(pageHeader.eyebrow).toBe('2 sessions · 2h 30m');
    expect(t.querySelector('button[aria-label="Go to today"]')).toBeNull();
  });

  it('coming back to Plan opens on this week, even after browsing another week', async () => {
    trainingStore.selectedDate = '2027-02-10';
    const t = await render();
    expect(trainingStore.selectedDate).toBe('2026-12-30');
    expect(t.querySelector('button[aria-label="Go to today"]')).toBeNull();
  });
});
