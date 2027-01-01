import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { flushSync, mount, unmount } from 'svelte';

const apiGet = vi.hoisted(() => vi.fn());
vi.mock('$lib/api', () => ({ api: { get: apiGet } }));

import GarminAttribution from './GarminAttribution.svelte';
import GarminDataNotes from './GarminDataNotes.svelte';
import GarminHeaderLabel from './GarminHeaderLabel.svelte';
import { garminConnection } from '$lib/stores/garminConnection.svelte';
import { claimGarminHeader, garminHeader } from '$lib/stores/garminHeader.svelte';

let mounted: ReturnType<typeof mount>[] = [];

function render(Component: any, props: Record<string, unknown> = {}) {
  const target = document.createElement('div');
  document.body.appendChild(target);
  const m = mount(Component, { target, props });
  mounted.push(m);
  flushSync();
  return { target, m };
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
    const { target } = render(GarminAttribution, { device: 'Forerunner 965' });
    expect(target.textContent?.trim()).toBe('Garmin Forerunner 965');
    expect(apiGet).not.toHaveBeenCalled();
  });

  it('shows just Garmin for an unknown device', () => {
    const { target } = render(GarminAttribution, { device: 'unknown' });
    expect(target.textContent?.trim()).toBe('Garmin');
  });

  it("uses the connection's device model when no device is given", async () => {
    apiGet.mockResolvedValue({ device_model: 'fenix 8', connected: true });
    const { target } = render(GarminAttribution);
    await settle();
    expect(apiGet).toHaveBeenCalledWith('/v1/sync/garmin/connection');
    expect(target.textContent?.trim()).toBe('Garmin fenix 8');
  });

  it('is plain text that takes the style it is given (no dot or own colour)', () => {
    const { target } = render(GarminAttribution, { device: 'Edge 1050', class: 'text-[12px] text-text2' });
    const el = target.querySelector('[data-testid="garmin-attribution"]')!;
    expect(el.className).toBe('text-[12px] text-text2');
    expect(el.children).toHaveLength(0);
  });
});

describe('GarminDataNotes', () => {
  it('claims nothing and renders nothing without Garmin data', () => {
    const { target } = render(GarminDataNotes, { source: false, derived: false });
    expect(target.innerHTML.replace(/<!---->/g, '').trim()).toBe('');
    expect(garminHeader.active).toBe(false);
  });

  it('puts the attribution in the page header by default, and takes it back on unmount', () => {
    const { target, m } = render(GarminDataNotes, { source: true, derived: true, device: 'Edge 1050' });
    expect(target.querySelector('[data-testid="garmin-data-notes"]')).toBeNull();
    expect(garminHeader).toEqual({ active: true, derivedOnly: false, device: 'Edge 1050' });
    unmount(m);
    mounted = mounted.filter((x) => x !== m);
    expect(garminHeader.active).toBe(false);
  });

  it('shows nothing for views whose numbers only build on Garmin data', () => {
    const { target } = render(GarminDataNotes, { derived: true, placement: 'inline' });
    expect(garminHeader.active).toBe(false);
    expect(target.querySelector('[data-testid="garmin-data-notes"]')).toBeNull();
  });

  it('renders one quiet inline line when asked', () => {
    const { target } = render(GarminDataNotes, { source: true, device: 'Edge 1050', placement: 'inline' });
    expect(target.querySelector('[data-testid="garmin-data-notes"]')?.textContent?.trim()).toBe('Garmin Edge 1050');
    expect(target.textContent).not.toContain('device-sourced');
    expect(garminHeader.active).toBe(false);
  });
});

describe('GarminHeaderLabel', () => {
  it('names the device when the data came from Garmin', () => {
    const { target } = render(GarminHeaderLabel, { source: true, device: 'Forerunner 965' });
    expect(target.textContent?.trim()).toBe('Garmin Forerunner 965');
  });

  it('says the numbers are derived in part from Garmin data otherwise', () => {
    const { target } = render(GarminHeaderLabel, { source: false, device: 'Forerunner 965' });
    expect(target.textContent?.trim()).toBe('via Garmin');
    expect(target.textContent).not.toContain('Forerunner');
    expect(apiGet).not.toHaveBeenCalled();
  });
});

describe('claimGarminHeader', () => {
  it("doesn't let an old page's cleanup clear a newer page's claim", () => {
    const releaseOld = claimGarminHeader({ device: 'Forerunner 965' });
    const releaseNew = claimGarminHeader({ derivedOnly: true });
    releaseOld();
    expect(garminHeader).toEqual({ active: true, derivedOnly: true, device: undefined });
    releaseNew();
    expect(garminHeader.active).toBe(false);
  });
});
