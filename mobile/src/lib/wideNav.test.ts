import { describe, expect, it } from 'vitest';
import { NAV_TABS } from './navTabs';
import { PALETTE_PAGES, WIDE_NAV, filterPalette, firstPaletteIndex, groupPalette, paletteItems, workoutsNeedLoading } from './wideNav';

describe('WIDE_NAV', () => {
  it('mirrors the five tabs with 1–5 shortcuts', () => {
    expect(WIDE_NAV.map((n) => n.id)).toEqual(NAV_TABS.map((t) => t.id));
    expect(WIDE_NAV.map((n) => n.key)).toEqual(['1', '2', '3', '4', '5']);
  });

  it('only links sub-views to routes the tab owns', () => {
    for (const item of WIDE_NAV) {
      const owned = NAV_TABS.find((t) => t.id === item.id)!.routes;
      for (const s of item.subs) for (const r of s.routes) expect(owned).toContain(r);
    }
  });
});

describe('PALETTE_PAGES', () => {
  it('gives every row a line icon (no uppercase text badges)', () => {
    for (const r of PALETTE_PAGES) expect(r.icon).toMatch(/^M/);
  });
});

describe('filterPalette', () => {
  it('returns everything for an empty query', () => {
    expect(filterPalette(PALETTE_PAGES, '  ')).toHaveLength(PALETTE_PAGES.length);
  });

  it('matches label or hint, case-insensitively', () => {
    expect(filterPalette(PALETTE_PAGES, 'SLEEP').map((r) => r.href)).toEqual(['/sleep', '/recovery', '/heart-rate']);
    expect(filterPalette(PALETTE_PAGES, 'ftp').map((r) => r.href)).toContain('/profile/training-settings');
  });
});

describe('filterPalette ranking', () => {
  it('puts label matches before hint-only matches', () => {
    expect(filterPalette(PALETTE_PAGES, 'sleep')[0].label).toBe('Sleep');
    expect(filterPalette(PALETTE_PAGES, 'strain')[0].label).toBe('Strain');
    expect(filterPalette(PALETTE_PAGES, 'zones')[0].label).toBe('Zones');
    expect(filterPalette(PALETTE_PAGES, 'recovery')[0].label).toBe('Recovery');
  });
  it('has a page row for each body and trends page', () => {
    const hrefs = PALETTE_PAGES.map((r) => r.href);
    for (const h of ['/recovery', '/sleep', '/strain', '/heart-rate', '/weight', '/readiness', '/trends', '/zones']) expect(hrefs).toContain(h);
  });
  it('keeps the original order within a tier', () => {
    const rows = [
      { group: 'A', label: 'Run b', hint: '', href: '/b' },
      { group: 'A', label: 'Easy', hint: 'run', href: '/c' },
      { group: 'A', label: 'Run a', hint: '', href: '/a' }
    ];
    expect(filterPalette(rows, 'run').map((r) => r.href)).toEqual(['/b', '/a', '/c']);
  });
});

describe('groupPalette', () => {
  it('keeps first-seen group order', () => {
    const groups = groupPalette(PALETTE_PAGES);
    expect(groups.map((g) => g.name)).toEqual(['Go to', 'Settings']);
    expect(groups[0].rows[0].label).toBe('Today');
  });
});

describe('palette items', () => {
  const hits = PALETTE_PAGES.slice(0, 2);
  it('puts "Ask coach" first while typing, for accounts that can use the coach', () => {
    const items = paletteItems(hits, 'run', true);
    expect(items[0]).toEqual({ kind: 'ask' });
    expect(firstPaletteIndex(items)).toBe(1);
    expect(firstPaletteIndex(paletteItems([], 'zzz', true))).toBe(0);
  });
  it('has no "Ask coach" for free accounts or an empty query', () => {
    expect(paletteItems(hits, 'run', false).some((i) => i.kind === 'ask')).toBe(false);
    expect(paletteItems(hits, '  ', true).some((i) => i.kind === 'ask')).toBe(false);
    expect(paletteItems([], 'zzz', false)).toEqual([]);
    expect(firstPaletteIndex(paletteItems(hits, 'run', false))).toBe(0);
  });
});

describe('palette workouts', () => {
  const now = 1_000_000_000;
  it('loads when never loaded or the last try failed', () => {
    expect(workoutsNeedLoading(0, now, '', '3:a:c')).toBe(true);
  });
  it('reuses a fresh list for the same workouts', () => {
    expect(workoutsNeedLoading(now - 60_000, now, '3:a:c', '3:a:c')).toBe(false);
  });
  it('reloads when stale or when the workouts changed', () => {
    expect(workoutsNeedLoading(now - 6 * 60_000, now, '3:a:c', '3:a:c')).toBe(true);
    expect(workoutsNeedLoading(now - 60_000, now, '3:a:c', '4:z:c')).toBe(true);
  });
});
