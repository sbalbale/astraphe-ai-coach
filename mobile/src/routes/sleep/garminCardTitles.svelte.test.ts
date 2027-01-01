import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { flushSync, mount, unmount } from 'svelte';
import { readable } from 'svelte/store';
import { format, subDays } from 'date-fns';

// Phone Sleep has no header eyebrow, so Garmin attribution goes in each card's title
// ("7-day trend · Garmin Forerunner 965") rather than adding an eyebrow line just for Garmin.

const store = vi.hoisted(() => ({
  biometrics: { series: [] as Record<string, unknown>[] },
  biometricsByDate: new Map<string, unknown>(),
  addSleep: vi.fn(),
  syncStatus: { integrations: { garmin: { connected: true } } },
  profile: null,
  readiness: 0,
  fetchAll: vi.fn(async () => {}),
  ensureBiometricsFrom: vi.fn(async () => {})
}));
const apiGet = vi.hoisted(() => vi.fn());
vi.mock('$lib/api', () => ({ api: { get: apiGet } }));
vi.mock('$lib/stores/athleteStore.svelte', () => ({ athleteStore: store }));
vi.mock('$app/stores', () => ({ page: readable({ url: new URL('http://localhost/sleep'), state: {} }) }));
vi.mock('$app/navigation', () => ({
  goto: vi.fn().mockResolvedValue(undefined),
  replaceState: vi.fn(),
  afterNavigate: vi.fn()
}));

import Page from './+page.svelte';
import { garminHeader } from '$lib/stores/garminHeader.svelte';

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

function week(source: string) {
  const today = new Date();
  return Array.from({ length: 7 }, (_, i) => ({
    date: format(subDays(today, 6 - i), 'yyyy-MM-dd'),
    sleep_score: 80,
    sleep_duration_min: 420,
    sleep_in_bed_min: 460,
    sleep_deep_pct: 20,
    sleep_rem_pct: 22,
    sleep_light_pct: 50,
    sleep_awake_pct: 8,
    metric_sources: { sleep_duration_min: source, sleep_score: source }
  }));
}

function load(source: string) {
  store.biometrics.series = week(source);
  store.biometricsByDate = new Map(store.biometrics.series.map((r) => [r.date as string, r]));
}

const heading = (target: HTMLElement, name: string) =>
  [...target.querySelectorAll('h2')].find((h) => h.textContent?.startsWith(name));

beforeEach(() => {
  apiGet.mockReset();
  apiGet.mockImplementation(async (url: string) =>
    url === '/v1/sync/garmin/connection' ? { device_model: 'Forerunner 965', connected: true } : {}
  );
});

afterEach(() => {
  mounted.forEach((m) => unmount(m));
  mounted = [];
  document.body.innerHTML = '';
});

describe('Sleep (phone): Garmin in the card titles', () => {
  it('puts "· Garmin [device]" in the titles of the cards showing Garmin sleep', async () => {
    load('garmin');
    const target = await render();
    await settle();
    expect(heading(target, 'Stages')?.textContent).toBe('Stages ·\u00a0Garmin Forerunner 965');
    const score = target.querySelector('section[aria-label="Sleep score"]')!;
    expect(score.textContent).toContain('Last night ·\u00a0Garmin Forerunner 965');
    expect(garminHeader.active).toBe(false);
  });

  it('shows no Garmin label for sleep from elsewhere', async () => {
    load('whoop');
    const target = await render();
    expect(heading(target, 'Stages')?.textContent).toBe('Stages');
    expect(target.querySelector('[data-testid="garmin-suffix"]')).toBeNull();
    expect(garminHeader.active).toBe(false);
  });
});
