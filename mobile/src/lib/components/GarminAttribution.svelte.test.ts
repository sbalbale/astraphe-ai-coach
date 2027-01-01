import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { flushSync, mount, unmount } from 'svelte';

const apiGet = vi.hoisted(() => vi.fn());
vi.mock('$lib/api', () => ({ api: { get: apiGet } }));

import GarminAttribution from './GarminAttribution.svelte';
import GarminDataNotes from './GarminDataNotes.svelte';
import { garminConnection } from '$lib/stores/garminConnection.svelte';

let mounted: ReturnType<typeof mount>[] = [];

function render(Component: any, props: Record<string, unknown> = {}) {
  const target = document.createElement('div');
  document.body.appendChild(target);
  mounted.push(mount(Component, { target, props }));
  flushSync();
  return target;
}

async function settle() {
  for (let i = 0; i < 5; i++) {
    await Promise.resolve();
    flushSync();
  }
}

beforeEach(() => {
  garminConnection.reset();
  apiGet.mockReset();
});

afterEach(() => {
  mounted.forEach((m) => unmount(m));
  mounted = [];
  document.body.innerHTML = '';
});

describe('GarminAttribution', () => {
  it('shows a workout device name', () => {
    const el = render(GarminAttribution, { device: 'Forerunner 965' });
    expect(el.textContent?.trim()).toBe('Garmin Forerunner 965');
    expect(apiGet).not.toHaveBeenCalled();
  });

  it('shows just Garmin for an unknown device', () => {
    const el = render(GarminAttribution, { device: 'unknown' });
    expect(el.textContent?.trim()).toBe('Garmin');
  });

  it("uses the connection's device model when no device is given", async () => {
    apiGet.mockResolvedValue({ device_model: 'fenix 8', connected: true });
    const el = render(GarminAttribution);
    await settle();
    expect(apiGet).toHaveBeenCalledWith('/v1/sync/garmin/connection');
    expect(el.textContent?.trim()).toBe('Garmin fenix 8');
  });

  it('shows the derived-insights note', () => {
    const el = render(GarminAttribution, { variant: 'derived' });
    expect(el.textContent?.trim()).toBe('Insights derived in part from Garmin device-sourced data');
  });
});

describe('GarminDataNotes', () => {
  it('renders nothing without Garmin data', () => {
    const el = render(GarminDataNotes, { source: false, derived: false });
    expect(el.querySelector('[data-testid="garmin-data-notes"]')).toBeNull();
  });

  it('shows attribution and the derived note', () => {
    const el = render(GarminDataNotes, { source: true, derived: true, device: 'Edge 1050' });
    expect(el.textContent).toContain('Garmin Edge 1050');
    expect(el.textContent).toContain('Insights derived in part from Garmin device-sourced data');
  });
});
