import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { flushSync, mount, unmount } from 'svelte';
import { readable } from 'svelte/store';
import { format, subDays } from 'date-fns';

// Phone Recovery has no header eyebrow, so Garmin attribution goes in each card's title
// ("7-day trend · Garmin Forerunner 965") rather than adding an eyebrow line just for Garmin.

const store = vi.hoisted(() => ({
  biometrics: { series: [] as Record<string, unknown>[] },
  biometricsByDate: new Map(),
  syncStatus: { integrations: { garmin: { connected: true } } },
  profile: null,
  readiness: 0,
  fetchAll: vi.fn(async () => {}),
  ensureBiometricsFrom: vi.fn(async () => {})
}));
const apiGet = vi.hoisted(() => vi.fn());
vi.mock('$lib/api', () => ({ api: { get: apiGet } }));
vi.mock('$lib/stores/athleteStore.svelte', () => ({ athleteStore: store }));
vi.mock('$app/stores', () => ({ page: readable({ url: new URL('http://localhost/recovery'), state: {} }) }));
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
    recovery_score: 60 + i,
    hrv_rmssd: 70,
    resting_hr: 48,
    sleep_score: 80,
    metric_sources: { hrv_rmssd: source, resting_hr: source }
  }));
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

describe('Recovery (phone): Garmin in the card titles', () => {
  it('puts "· Garmin [device]" in the title of each card showing Garmin data', async () => {
    store.biometrics.series = week('garmin');
    const target = await render();
    await settle();
    expect(heading(target, '7-day trend')?.textContent).toBe('7-day trend ·\u00a0Garmin Forerunner 965');
    expect(heading(target, 'vs your baseline')?.textContent).toBe('vs your baseline ·\u00a0Garmin Forerunner 965');
    const suffix = heading(target, '7-day trend')!.querySelector('[data-testid="garmin-suffix"]')!;
    expect(suffix.className).toContain('text-text2');
    expect(suffix.className).toContain('font-mono');
    // Nothing in the page header: there's no eyebrow here to add it to.
    expect(garminHeader.active).toBe(false);
  });

  it('shows no Garmin label when the data came from elsewhere', async () => {
    store.biometrics.series = week('whoop');
    const target = await render();
    expect(heading(target, '7-day trend')?.textContent).toBe('7-day trend');
    expect(target.querySelector('[data-testid="garmin-suffix"]')).toBeNull();
    expect(target.textContent).not.toContain('Garmin Forerunner');
    expect(garminHeader.active).toBe(false);
  });
});
