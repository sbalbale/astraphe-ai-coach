/**
 * Wide (tablet / desktop) navigation model: the five sections of `navTabs.ts` with
 * their 1–5 keyboard shortcuts, sidebar icons and Training's sub-views.
 */
export type WideNavItem = {
  id: string;
  label: string;
  href: string;
  key: string;
  icon: string;
  subs: { label: string; href: string; routes: string[] }[];
};

export const WIDE_NAV: WideNavItem[] = [
  {
    id: '/dashboard',
    label: 'Today',
    href: '/dashboard',
    key: '1',
    icon: 'M8 12a4 4 0 1 0 8 0a4 4 0 1 0-8 0M12 2v2M12 20v2M2 12h2M20 12h2M4.9 4.9l1.4 1.4M17.7 17.7l1.4 1.4M4.9 19.1l1.4-1.4M17.7 6.3l1.4-1.4',
    subs: []
  },
  {
    id: '/training',
    label: 'Training',
    href: '/training',
    key: '2',
    icon: 'M3 12h4l3-7 4 14 3-7h4',
    subs: [
      { label: 'Log', href: '/training', routes: ['/training'] },
      { label: 'Trends & zones', href: '/trends', routes: ['/trends', '/zones'] }
    ]
  },
  {
    id: '/recovery',
    label: 'Body',
    href: '/recovery',
    key: '3',
    icon: 'M20.8 8.6a5 5 0 0 0-8.8-3.2 5 5 0 0 0-8.8 3.2c0 5.4 8.8 11 8.8 11s8.8-5.6 8.8-11z',
    subs: [
      { label: 'Overview', href: '/recovery', routes: ['/recovery', '/sleep', '/strain'] },
      { label: 'Heart rate', href: '/heart-rate', routes: ['/heart-rate'] },
      { label: 'Weight', href: '/weight', routes: ['/weight'] }
    ]
  },
  {
    id: '/plan',
    label: 'Plan',
    href: '/plan',
    key: '4',
    icon: 'M6 5h12a3 3 0 0 1 3 3v10a3 3 0 0 1-3 3H6a3 3 0 0 1-3-3V8a3 3 0 0 1 3-3zM3 10h18M8 3v4M16 3v4',
    subs: []
  },
  {
    id: '/chat',
    label: 'Coach',
    href: '/chat',
    key: '5',
    icon: 'M21 12a8 8 0 0 1-11.6 7.1L4 20l1-4.6A8 8 0 1 1 21 12z',
    subs: []
  }
];

/**
 * A ⌘K palette row. `icon` is an SVG path (24px box, line style) drawn in the row's
 * badge; recent workouts use a sport `glyph` (a UiIcon name) instead.
 */
export type PaletteRow = {
  group: string;
  icon?: string;
  glyph?: string;
  label: string;
  hint: string;
  href: string;
  key?: string;
};

const navIcon = (id: string) => WIDE_NAV.find((n) => n.id === id)?.icon ?? '';

/** Line-icon paths for the palette's page and settings rows. */
export const PALETTE_ICONS = {
  trends: 'M4 19h16M5 15l4-4 3 3 7-7M15 7h4v4',
  heartRate:
    'M20.8 8.6a5 5 0 0 0-8.8-3.2 5 5 0 0 0-8.8 3.2c0 5.4 8.8 11 8.8 11s8.8-5.6 8.8-11zM7 11h3l1.5-2.5 2 5 1.5-2.5h2',
  weight: 'M7 4h10a3 3 0 0 1 3 3v10a3 3 0 0 1-3 3H7a3 3 0 0 1-3-3V7a3 3 0 0 1 3-3zM9 11a3 3 0 0 1 6 0M12 11l1.5-2',
  readiness: 'M4 17a8 8 0 1 1 16 0M12 17l4-5',
  sleep: 'M20 14.5A8 8 0 1 1 9.5 4a6.5 6.5 0 0 0 10.5 10.5z',
  strain: 'M13 3 5 14h6l-1 7 8-11h-6l1-7z',
  zones: 'M4 20V14M9 20V10M14 20V6M19 20V3',
  profile: 'M8 8a4 4 0 1 0 8 0a4 4 0 1 0-8 0M4 21a8 8 0 0 1 16 0',
  apps: 'M10 14a4 4 0 0 0 5.7 0l3-3a4 4 0 0 0-5.7-5.7l-1 1M14 10a4 4 0 0 0-5.7 0l-3 3a4 4 0 0 0 5.7 5.7l1-1',
  settings: 'M4 6h9M17 6h3M4 12h3M11 12h9M4 18h11M19 18h1M15 4v4M9 10v4M17 16v4',
  personal:
    'M5 5h14a2 2 0 0 1 2 2v10a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V7a2 2 0 0 1 2-2zM7 10a2 2 0 1 0 4 0a2 2 0 1 0-4 0M6.5 16a3 3 0 0 1 5 0M14 10h4M14 14h3'
};

/** Static rows of the ⌘K palette; recent workouts are added at runtime. */
export const PALETTE_PAGES: PaletteRow[] = [
  { group: 'Go to', icon: navIcon('/dashboard'), label: 'Today', hint: 'Session, readiness, coach note', href: '/dashboard', key: '1' },
  { group: 'Go to', icon: navIcon('/training'), label: 'Training log', hint: 'Activities, map, charts, laps', href: '/training', key: '2' },
  { group: 'Go to', icon: PALETTE_ICONS.trends, label: 'Trends', hint: 'Fitness, fatigue, weekly TSS', href: '/trends' },
  { group: 'Go to', icon: PALETTE_ICONS.zones, label: 'Zones', hint: 'Time in heart rate and power zones', href: '/zones' },
  { group: 'Go to', icon: navIcon('/recovery'), label: 'Body', hint: 'Recovery, sleep, strain', href: '/recovery', key: '3' },
  { group: 'Go to', icon: navIcon('/recovery'), label: 'Recovery', hint: 'Recovery score, HRV, resting heart rate', href: '/recovery' },
  { group: 'Go to', icon: PALETTE_ICONS.sleep, label: 'Sleep', hint: 'Nights, stages, log sleep', href: '/sleep' },
  { group: 'Go to', icon: PALETTE_ICONS.strain, label: 'Strain', hint: 'Day load, fitness, fatigue, form', href: '/strain' },
  { group: 'Go to', icon: PALETTE_ICONS.heartRate, label: 'Heart rate', hint: 'Full day, sleep and workouts', href: '/heart-rate' },
  { group: 'Go to', icon: PALETTE_ICONS.weight, label: 'Weight', hint: 'Trend, goal, weigh-ins', href: '/weight' },
  { group: 'Go to', icon: navIcon('/plan'), label: 'Plan', hint: 'Month and week calendar', href: '/plan', key: '4' },
  { group: 'Go to', icon: navIcon('/chat'), label: 'Coach', hint: 'Conversations', href: '/chat', key: '5' },
  { group: 'Go to', icon: PALETTE_ICONS.readiness, label: 'Readiness', hint: 'What goes into today’s score', href: '/readiness' },
  { group: 'Settings', icon: PALETTE_ICONS.profile, label: 'Profile', hint: 'Account and preferences', href: '/profile' },
  { group: 'Settings', icon: PALETTE_ICONS.apps, label: 'Connected apps', hint: 'Garmin, WHOOP, Intervals.icu', href: '/profile/connections' },
  { group: 'Settings', icon: PALETTE_ICONS.settings, label: 'Training settings', hint: 'FTP, threshold HR, zones', href: '/profile/training-settings' },
  { group: 'Settings', icon: PALETTE_ICONS.personal, label: 'Personal info', hint: 'Name, weight, birthday', href: '/profile/personal-info' }
];

/**
 * Rows matching `query` (all rows when empty). Rows whose label starts with the query come
 * first, then other label matches, then rows that only match on their hint; the original order
 * holds within each, so "sleep" puts the Sleep page before Body ("Recovery, sleep, strain").
 */
export function filterPalette(rows: PaletteRow[], query: string): PaletteRow[] {
  const q = query.trim().toLowerCase();
  if (!q) return rows;
  const rank = (r: PaletteRow): number => {
    const label = r.label.toLowerCase();
    if (label.startsWith(q)) return 0;
    if (label.includes(q)) return 1;
    return r.hint.toLowerCase().includes(q) ? 2 : -1;
  };
  return rows
    .map((r, i) => ({ r, i, k: rank(r) }))
    .filter((x) => x.k >= 0)
    .sort((a, b) => a.k - b.k || a.i - b.i)
    .map((x) => x.r);
}

/** Group rows for display, keeping first-seen group order. */
export function groupPalette(rows: PaletteRow[]): { name: string; rows: PaletteRow[] }[] {
  const out: { name: string; rows: PaletteRow[] }[] = [];
  for (const r of rows) {
    let g = out.find((x) => x.name === r.group);
    if (!g) out.push((g = { name: r.group, rows: [] }));
    g.rows.push(r);
  }
  return out;
}

/** A palette entry in arrow-key order: the "Ask coach" row or a page/workout result. */
export type PaletteItem = { kind: 'ask' } | { kind: 'row'; row: PaletteRow };

/**
 * Arrow-key order: "Ask coach" first while there is a query and the account can use the
 * coach (premium or trial), then every hit.
 */
export function paletteItems(hits: PaletteRow[], query: string, canAsk: boolean): PaletteItem[] {
  return [
    ...(query.trim() && canAsk ? [{ kind: 'ask' as const }] : []),
    ...hits.map((row) => ({ kind: 'row' as const, row }))
  ];
}

/** The row highlighted when results change: the first page/workout hit, else "Ask coach" (or 0). */
export function firstPaletteIndex(items: PaletteItem[]): number {
  const i = items.findIndex((it) => it.kind === 'row');
  return i >= 0 ? i : 0;
}

/** Recent workouts in the palette are fetched again after this long. */
export const PALETTE_WORKOUTS_TTL_MS = 5 * 60_000;

/**
 * Should the palette fetch its recent workouts on open? Yes when it never got them (or the
 * last try failed, `fetchedAt` 0), when they're older than the TTL, or when the athlete's
 * workouts changed since (`fetchedKey` vs `currentKey`).
 */
export function workoutsNeedLoading(
  fetchedAt: number,
  now: number,
  fetchedKey: string,
  currentKey: string,
  ttlMs = PALETTE_WORKOUTS_TTL_MS
): boolean {
  return !fetchedAt || now - fetchedAt > ttlMs || fetchedKey !== currentKey;
}
