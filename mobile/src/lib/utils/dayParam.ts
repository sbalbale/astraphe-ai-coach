import { format } from 'date-fns';

const DAY_RE = /^(\d{4})-(\d{2})-(\d{2})$/;

/**
 * The `?day=` of a Body page (Recovery / Sleep / Strain): a real yyyy-MM-dd calendar day
 * that isn't after today (the device-local day). Anything else (missing, garbage, an
 * impossible date like 2026-02-30, a future day) is null.
 */
export function parseDayParam(raw: string | null | undefined, now: Date = new Date()): string | null {
  if (typeof raw !== 'string') return null;
  const m = DAY_RE.exec(raw);
  if (!m) return null;
  const [y, mo, d] = [Number(m[1]), Number(m[2]), Number(m[3])];
  const date = new Date(y, mo - 1, d);
  if (date.getFullYear() !== y || date.getMonth() !== mo - 1 || date.getDate() !== d) return null;
  return raw <= format(now, 'yyyy-MM-dd') ? raw : null;
}

/**
 * The URL with `?day=` set to the picked day, or without it when the day is today.
 * Null when the URL already says that, so callers only touch history when it changes.
 */
export function withDayParam(url: URL, day: string, todayStr: string): URL | null {
  const want = day === todayStr ? null : day;
  if (url.searchParams.get('day') === want) return null;
  const next = new URL(url);
  if (want) next.searchParams.set('day', want);
  else next.searchParams.delete('day');
  return next;
}

/**
 * The day a Body page opens on: the URL's `?day=` when there is one (today if it's invalid),
 * else the day remembered from another Body tab, else today.
 */
export function startDay(url: URL, remembered: string | null, now: Date = new Date()): string {
  const today = format(now, 'yyyy-MM-dd');
  if (url.searchParams.has('day')) return parseDayParam(url.searchParams.get('day'), now) ?? today;
  return parseDayParam(remembered, now) ?? today;
}

/**
 * The address bar's URL in the browser, else the fallback (SSR). After a shallow
 * replaceState, SvelteKit's page.url (and the URL a Back/Forward onto that entry loads)
 * can still be the one the page was navigated to, so ?day= is read from here.
 */
export function liveUrl(fallback: URL): URL {
  return typeof location !== 'undefined' ? new URL(location.href) : fallback;
}
