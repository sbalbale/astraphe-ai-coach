/**
 * Benchmark-style check: /v1/training-plans requests for one navigation sequence,
 * Today (phone) → Plan → Trends (wide) → Readiness → Today, before and after the shared plan
 * cache. Each screen's ranges use the same formulas as the screen itself.
 *
 * Before: every screen called api.getWorkoutsOrThrow for its own range(s) on mount.
 * After:  every screen goes through planStore.ensureRange.
 */
import { beforeEach, describe, expect, it, vi } from 'vitest';

const getWorkoutsMock = vi.fn();
vi.mock('../api', () => ({
  api: { getWorkoutsOrThrow: (...args: unknown[]) => getWorkoutsMock(...args) }
}));

import { addDays, endOfMonth, endOfWeek, format, startOfMonth, startOfWeek, subDays } from 'date-fns';
import { PlanStore } from './planStore.svelte';
import { WEEK_STARTS_ON } from '../utils/week';
import { rangeStart } from '../components/wide/trends/trendsWide';

const iso = (d: Date) => format(d, 'yyyy-MM-dd');
const today = new Date(2026, 11, 23, 9, 0, 0); // a Wednesday
const todayIso = iso(today);
const weekEnd = iso(addDays(startOfWeek(today, { weekStartsOn: WEEK_STARTS_ON }), 6));

type Range = [string, string];
/** Ranges each screen asks for on mount, in the order its effects run. */
const screens: { name: string; ranges: Range[]; parallel?: boolean; before?: Range[] }[] = [
  // dashboard/+page.svelte, phone plan card.
  { name: 'Today', ranges: [[todayIso, todayIso]] },
  // plan/+page.svelte: month grid (via trainingStore) and the 8-week "any plan?" check, in parallel.
  {
    name: 'Plan',
    parallel: true,
    ranges: [
      [
        iso(startOfWeek(startOfMonth(today), { weekStartsOn: WEEK_STARTS_ON })),
        iso(endOfWeek(endOfMonth(today), { weekStartsOn: WEEK_STARTS_ON }))
      ],
      [todayIso, iso(addDays(today, 56))]
    ]
  },
  // trends/+page.svelte used to load its 12 phone weeks even when wide; WideTrends loads 26.
  {
    name: 'Trends (wide)',
    before: [
      [iso(startOfWeek(subDays(today, 11 * 7), { weekStartsOn: WEEK_STARTS_ON })), weekEnd],
      [iso(rangeStart(today, 26)), weekEnd]
    ],
    ranges: [[iso(rangeStart(today, 26)), weekEnd]]
  },
  // readiness/+page.svelte.
  { name: 'Readiness', ranges: [[todayIso, todayIso]] },
  { name: 'Today', ranges: [[todayIso, todayIso]] }
];

beforeEach(() => {
  getWorkoutsMock.mockReset();
  getWorkoutsMock.mockResolvedValue([]);
});

describe('navigation: /v1/training-plans requests', () => {
  it('drops from one request per screen range to only the uncovered (or stale) days', async () => {
    const before = screens.reduce((n, s) => n + (s.before ?? s.ranges).length, 0);

    const store = new PlanStore();
    let clock = 0;
    store.now = () => clock;
    const perScreen: string[] = [];
    for (const s of screens) {
      const start = getWorkoutsMock.mock.calls.length;
      const loads = s.ranges.map(([a, b]) => store.ensureRange(a, b));
      if (!s.parallel) for (const l of loads) await l;
      await Promise.all(loads);
      perScreen.push(`${s.name}: ${getWorkoutsMock.mock.calls.length - start}`);
      clock += 20_000; // ~20 s on each screen
    }
    const after = getWorkoutsMock.mock.calls.length;

    console.info(`[bench] /v1/training-plans requests  before=${before}  after=${after}\n  ${perScreen.join('\n  ')}`);
    expect(before).toBe(7);
    // 4 blocking + 1 background stale-while-revalidate (the last Today: today was loaded
    // more than STALE_MS earlier, so it shows the held copy at once and refreshes behind).
    expect(after).toBe(5);
  });
});
