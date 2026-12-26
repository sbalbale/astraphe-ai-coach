/**
 * Shared cache of planned sessions (`/v1/training-plans`), by calendar day.
 *
 * Every screen that shows the plan asks for a date range through `ensureRange`; only the days
 * not already held are requested (contiguous gaps become one request each), a day already
 * being fetched by someone else is awaited instead of requested again, and days older than
 * STALE_MS are served from the cache at once while a background request refreshes them
 * (stale-while-revalidate). Read the sessions reactively with `slice(start, end)`.
 *
 * Any plan write calls `invalidate()` (api.ts does it for every training-plans mutation through
 * planEvents.ts): held days must then be fetched again, and awaited, before they are trusted
 * (the old copy stays visible meanwhile); responses already in flight are dropped; and
 * `version` bumps for screens that stay mounted while something else changes the plan.
 */
import { untrack } from 'svelte';
import type { Workout } from '../types/training';
import { api } from '../api';
import { compareWorkouts } from '../utils/sessionOrder';
import { onPlanChanged } from '../planEvents';
import { isPremiumRequired } from '../apiError';

/** Held days younger than this are served without a request. */
export const STALE_MS = 60_000;

const ISO_DAY = /^(\d{4})-(\d{2})-(\d{2})$/;

function toUtc(iso: string): number {
  const m = ISO_DAY.exec(iso);
  return m ? Date.UTC(Number(m[1]), Number(m[2]) - 1, Number(m[3])) : NaN;
}

function fromUtc(t: number): string {
  return new Date(t).toISOString().slice(0, 10);
}

/** Every calendar day in [start, end] (either order); [] for a malformed date. */
export function daysInRange(start: string, end: string): string[] {
  let a = toUtc(start);
  let b = toUtc(end);
  if (Number.isNaN(a) || Number.isNaN(b)) return [];
  if (a > b) [a, b] = [b, a];
  const out: string[] = [];
  for (let t = a; t <= b; t += 86_400_000) out.push(fromUtc(t));
  return out;
}

/** Held days between two missing stretches that are re-fetched rather than split into two requests. */
export const MERGE_GAP_DAYS = 7;

/**
 * Ordered days grouped into runs of consecutive days, as [first, last] pairs. Two runs closer
 * than `mergeGap` days are joined when `canBridge` allows every day between them (one request
 * that re-reads a few held days beats an extra round trip).
 */
export function contiguousRuns(
  days: string[],
  mergeGap = 0,
  canBridge: (day: string) => boolean = () => true
): [string, string][] {
  const runs: [string, string][] = [];
  let prev = NaN;
  for (const d of days) {
    const t = toUtc(d);
    const gap = Math.round((t - prev) / 86_400_000) - 1;
    const last = runs[runs.length - 1];
    if (last && gap === 0) last[1] = d;
    else if (last && gap > 0 && gap <= mergeGap && daysInRange(fromUtc(prev + 86_400_000), fromUtc(t - 86_400_000)).every(canBridge))
      last[1] = d;
    else runs.push([d, d]);
    prev = t;
  }
  return runs;
}

type DayFetch = Promise<void>;
/** What a subscriber is told: `premiumRequired` when everything was dropped after a premium 403. */
export type PlanChange = { premiumRequired: boolean };
/** `fetchedAt` of a day invalidated by a plan write: refetched (and awaited) before it is trusted. */
const INVALID = -1;

export class PlanStore {
  /** Day -> its sessions (hardest first). A day present here has been loaded (maybe empty). */
  private days = $state.raw<ReadonlyMap<string, Workout[]>>(new Map());
  /** Bumped by `invalidate()`: read it in an effect to reload after a plan change elsewhere. */
  version = $state(0);
  /** Day -> when it was last loaded (ms); 0 once invalidated. Not reactive. */
  private fetchedAt = new Map<string, number>();
  /** Day -> the request that last answered it (an older request never overwrites a newer one). */
  private daySeq = new Map<string, number>();
  private requestSeq = 0;
  /** Day -> the request currently loading it. */
  private inflight = new Map<string, DayFetch>();
  /** Bumped by invalidate/reset: a response for an older epoch is dropped. */
  private epoch = 0;
  /** Bumped by reset only: a response from before it (another user) is dropped. */
  private userEpoch = 0;
  private listeners = new Set<(change: PlanChange) => void>();
  /** Injectable clock (tests). */
  now: () => number = () => Date.now();

  /** Sessions in [start, end], by date then hardest first. Reactive. */
  slice(start: string, end: string): Workout[] {
    const days = this.days;
    const out: Workout[] = [];
    for (const d of daysInRange(start, end)) {
      const rows = days.get(d);
      if (rows) out.push(...rows);
    }
    return out;
  }

  /** Every day of [start, end] has been loaded at least once (fresh or stale). Reactive. */
  covers(start: string, end: string): boolean {
    const days = this.days;
    const range = daysInRange(start, end);
    return range.length > 0 && range.every((d) => days.has(d));
  }

  /**
   * Make sure [start, end] is loaded, and resolve with its sessions.
   * - Missing days, and days invalidated by a plan write, are fetched and awaited (the held
   *   copy of an invalidated day stays visible through `slice` meanwhile).
   * - Days merely older than STALE_MS resolve from the cache at once and refresh in the
   *   background (stale-while-revalidate).
   * - `force` refetches the whole range and waits for it.
   * Throws ApiError when a needed request fails (premium 403 included), like
   * api.getWorkoutsOrThrow.
   */
  async ensureRange(start: string, end: string, opts: { force?: boolean } = {}, attempt = 0): Promise<Workout[]> {
    const range = daysInRange(start, end);
    if (!range.length) return [];
    const now = this.now();
    const missing: string[] = [];
    const stale: string[] = [];
    const waits = new Set<DayFetch>();
    for (const d of range) {
      const at = this.fetchedAt.get(d);
      const usable = at !== undefined && at !== INVALID;
      const pending = this.inflight.get(d);
      if (pending && !opts.force) {
        // Wait for someone else's request only when there is nothing usable to show; a
        // background refresh of a held day must not hold (or fail) this caller.
        if (!usable) waits.add(pending);
        continue;
      }
      if (opts.force || !usable) missing.push(d);
      else if (now - at >= STALE_MS) stale.push(d);
    }
    const fetched = new Set<string>();
    const bridgeable = (d: string) => !this.inflight.has(d);
    for (const [a, b] of contiguousRuns(missing, MERGE_GAP_DAYS, bridgeable)) {
      for (const d of daysInRange(a, b)) fetched.add(d);
      waits.add(this.fetchRun(a, b));
    }
    const staleLeft = stale.filter((d) => !fetched.has(d));
    for (const [a, b] of contiguousRuns(staleLeft, MERGE_GAP_DAYS, bridgeable)) {
      // Background refresh: a failure keeps the stale copy.
      this.fetchRun(a, b).catch((e) => console.warn('[planStore] background refresh failed:', e));
    }
    await Promise.all(waits);
    // A plan write landed while we waited: that answer predates it and was dropped. Ask again.
    const unsettled = range.some((d) => {
      const at = this.fetchedAt.get(d);
      return at === undefined || at === INVALID;
    });
    if (unsettled && attempt < 3) return this.ensureRange(start, end, opts, attempt + 1);
    return untrack(() => this.slice(start, end));
  }

  /**
   * One planned session on `day`, or null. A held day that doesn't have it (added or moved
   * since it was loaded) is asked of the server rather than answered from the cache.
   */
  async findSession(day: string, id: string, opts: { force?: boolean } = {}): Promise<Workout | null> {
    let rows = await this.ensureRange(day, day, opts);
    if (!opts.force && !rows.some((r) => r.id === id)) rows = await this.ensureRange(day, day, { force: true });
    return rows.find((r) => r.id === id) ?? null;
  }

  /**
   * A plan write happened: every held day must be fetched again before it is trusted (its old
   * copy stays visible meanwhile), and requests already running are ignored (they predate it).
   */
  invalidate(): void {
    this.epoch++;
    for (const d of this.fetchedAt.keys()) this.fetchedAt.set(d, INVALID);
    this.inflight.clear();
    this.version++;
  }

  /** Forget everything (sign-out / user switch). */
  reset(): void {
    this.userEpoch++;
    this.clear();
  }

  private clear(): void {
    this.epoch++;
    this.fetchedAt.clear();
    this.daySeq.clear();
    this.inflight.clear();
    this.days = new Map();
  }

  /** No plan access any more: drop everything and tell listeners why. */
  private dropForPremium(): void {
    this.clear();
    this.version++;
    for (const fn of this.listeners) fn({ premiumRequired: true });
  }

  /** Called after each change to the held sessions; returns an unsubscribe. */
  subscribe(fn: (change: PlanChange) => void): () => void {
    this.listeners.add(fn);
    return () => this.listeners.delete(fn);
  }

  private fetchRun(start: string, end: string): DayFetch {
    const epoch = this.epoch;
    const userEpoch = this.userEpoch;
    const seq = ++this.requestSeq;
    const runDays = daysInRange(start, end);
    const p: DayFetch = api.getWorkoutsOrThrow(start, end).then(
      (rows) => {
        // Another user, or a plan write since this request started: its answer is not trusted.
        if (userEpoch !== this.userEpoch || epoch !== this.epoch) return;
        this.write(runDays, Array.isArray(rows) ? rows : [], seq);
      },
      (e) => {
        // No plan access any more (trial ended, downgraded): nothing held may be shown. Drop
        // it, bump `version` and tell listeners, so screens show the premium note.
        if (userEpoch === this.userEpoch && isPremiumRequired(e)) this.dropForPremium();
        throw e;
      }
    );
    for (const d of runDays) this.inflight.set(d, p);
    const clear = () => {
      for (const d of runDays) if (this.inflight.get(d) === p) this.inflight.delete(d);
    };
    p.then(clear, clear);
    return p;
  }

  private write(allDays: string[], rows: Workout[], seq: number): void {
    // Days a later request already answered keep that answer.
    const newer = (d: string) => (this.daySeq.get(d) ?? -1) > seq;
    const runDays = allDays.filter((d) => !newer(d));
    if (!runDays.length) return;
    const inRun = new Set(runDays);
    const byDay = new Map<string, Workout[]>(runDays.map((d) => [d, []]));
    const ids = new Set<string>();
    for (const w of rows) {
      const d = typeof w?.date === 'string' ? w.date.slice(0, 10) : '';
      if (!inRun.has(d) || ids.has(w.id)) continue;
      ids.add(w.id);
      byDay.get(d)!.push(w);
    }
    const next = new Map(untrack(() => this.days));
    // A session that moved into this range is no longer on its old (held) day.
    for (const [d, list] of next) {
      if (inRun.has(d) || newer(d) || !list.some((w) => ids.has(w.id))) continue;
      next.set(d, list.filter((w) => !ids.has(w.id)));
    }
    const at = this.now();
    for (const [d, list] of byDay) {
      next.set(d, list.sort(compareWorkouts));
      this.fetchedAt.set(d, at);
      this.daySeq.set(d, seq);
    }
    this.days = next;
    for (const fn of this.listeners) fn({ premiumRequired: false });
  }
}

export const planStore = new PlanStore();

onPlanChanged(() => planStore.invalidate());
