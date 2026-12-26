import { format } from 'date-fns';

/**
 * The device-local calendar day (YYYY-MM-DD) of a timestamp. `started_at.slice(0, 10)`
 * is the *UTC* day, so an evening workout west of UTC landed on the next day.
 * Plain dates ("2026-11-02") are returned unchanged.
 */
export function localDay(value: unknown): string {
  if (typeof value !== 'string' || !value) return '';
  if (/^\d{4}-\d{2}-\d{2}$/.test(value)) return value;
  const d = new Date(value);
  return Number.isNaN(d.getTime()) ? '' : format(d, 'yyyy-MM-dd');
}

/**
 * Rows grouped by the device-local day of `started_at`, in their original order. One pass
 * (one parse per row) instead of filtering the whole list once per day shown.
 */
export function groupByLocalDay<T extends { started_at?: unknown }>(
  rows: readonly T[] | null | undefined
): Map<string, T[]> {
  const out = new Map<string, T[]>();
  for (const row of rows ?? []) {
    const day = localDay(row?.started_at);
    if (!day) continue;
    const list = out.get(day);
    if (list) list.push(row);
    else out.set(day, [row]);
  }
  return out;
}

/** Rows keyed by their `date` field's YYYY-MM-DD prefix; the first row for a day wins (like `.find`). */
export function indexByDate<T extends { date?: unknown }>(rows: readonly T[] | null | undefined): Map<string, T> {
  const out = new Map<string, T>();
  for (const row of rows ?? []) {
    const d = row?.date;
    const key = typeof d === 'string' ? d.slice(0, 10) : '';
    if (key && !out.has(key)) out.set(key, row);
  }
  return out;
}

/**
 * The row that started last, in one pass (no sort). Each `started_at` is parsed once, so
 * mixed offsets ("Z" vs "+00:00", fractional seconds) still compare correctly. Ties keep
 * the earlier row, like a stable sort.
 */
export function newestByStart<T extends { started_at?: unknown }>(rows: readonly T[] | null | undefined): T | undefined {
  let best: T | undefined;
  let bestMs = -Infinity;
  for (const row of rows ?? []) {
    const v = row?.started_at;
    const ms =
      typeof v === 'string' ? Date.parse(v)
      : typeof v === 'number' || v instanceof Date ? new Date(v).getTime()
      : NaN;
    if (Number.isNaN(ms)) {
      if (best === undefined) best = row;
      continue;
    }
    if (ms > bestMs) {
      bestMs = ms;
      best = row;
    }
  }
  return best;
}
