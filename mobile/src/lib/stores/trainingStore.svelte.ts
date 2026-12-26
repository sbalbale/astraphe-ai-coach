import { format, isWithinInterval } from 'date-fns';
import { SvelteDate } from 'svelte/reactivity';
import type { Interval, Workout } from '../types/training';
import { api } from '../api';
import { ApiError, isPremiumRequired } from '../apiError';
import { compareWorkouts } from '../utils/sessionOrder';
import { reportError } from '$lib/clientLog';
import { planStore } from './planStore.svelte';

function parseIsoLocal(yyyyMmDd: string): Date {
  // Create a local-time Date at noon to avoid timezone/DST edge shifting.
  // Expecting strict YYYY-MM-DD.
  const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(yyyyMmDd);
  if (!m) return new Date(NaN);

  const year = Number(m[1]);
  const monthIndex = Number(m[2]) - 1;
  const day = Number(m[3]);
  return new Date(year, monthIndex, day, 12, 0, 0, 0);
}

/** By date, then hardest first: the order Today and Plan both show a day's sessions in. */
const sortByDateThenTitle = (a: Workout, b: Workout): number => compareWorkouts(a, b);

function dedupeWorkoutsById(workouts: Workout[]): Workout[] {
  return Array.from(new Map(workouts.map((w) => [w.id, w])).values());
}

function withinInclusive(iso: string, startIso: string, endIso: string): boolean {
  const start = parseIsoLocal(startIso);
  const end = parseIsoLocal(endIso);
  const d = parseIsoLocal(iso);

  if (Number.isNaN(start.getTime()) || Number.isNaN(end.getTime()) || Number.isNaN(d.getTime()))
    return false;

  const interval =
    start.getTime() <= end.getTime()
      ? { start, end }
      : { start: end, end: start };

  return isWithinInterval(d, interval);
}

export class TrainingState {
  workouts = $state.raw<Workout[]>([]);
  selectedDate = $state<string>(format(new SvelteDate(), 'yyyy-MM-dd'));
  isLoading = $state(false);
  /** True when the latest fetch failed; `workouts` then still holds the last good load. */
  loadError = $state(false);
  /** The last fetch was refused with the premium 403 (plans are premium): show the premium
   * note, not an error. */
  premiumRequired = $state(false);
  /** Ignores stale HTTP completions when month/range changes quickly or effects overlap. */
  private fetchGeneration = 0;
  /** The range `workouts` shows, kept in step with the shared plan cache. */
  private range: { start: string; end: string } | null = null;
  /** Optimistic writes in flight: the cache doesn't hold them yet, so don't sync from it. */
  private pendingWrites = 0;

  constructor() {
    // A background refresh (or another screen's load) changed the shared cache: show it.
    planStore.subscribe(({ premiumRequired }) => {
      if (premiumRequired) {
        // A background refresh was refused for premium: same as a refused load (Plan shows
        // the premium note and refreshes the tier).
        this.fetchGeneration++;
        this.workouts = [];
        this.loadError = false;
        this.isLoading = false;
        this.premiumRequired = true;
        return;
      }
      const r = this.range;
      if (!r || this.premiumRequired || this.pendingWrites) return;
      this.workouts = this.rangeRows(r.start, r.end);
    });
  }

  private rangeRows(start: string, end: string): Workout[] {
    return dedupeWorkoutsById(planStore.slice(start, end))
      .filter((w) => withinInclusive(w.date, start, end))
      .sort(sortByDateThenTitle);
  }

  workoutsForSelectedDate = $derived.by(() =>
    this.workouts.filter((w) => w.date === this.selectedDate),
  );

  workoutsForCurrentMonth = $derived.by(() => {
    const monthPrefix = this.selectedDate.slice(0, 7); // YYYY-MM
    return this.workouts.filter((w) => w.date.slice(0, 7) === monthPrefix);
  });

  /** Forget the signed-in user's plan (sign-out / user switch). */
  reset() {
    this.fetchGeneration++; // drop any in-flight response
    this.range = null;
    this.workouts = [];
    this.isLoading = false;
    this.loadError = false;
    this.premiumRequired = false;
    this.selectedDate = format(new SvelteDate(), 'yyyy-MM-dd');
  }

  /**
   * Load [startDate, endDate] through the shared plan cache: a range already held shows at
   * once (refreshed in the background when stale). `force` always asks the server (Retry, and
   * the refresh after a write).
   */
  async fetchWorkouts(startDate: string, endDate: string, opts: { force?: boolean } = {}) {
    const generation = ++this.fetchGeneration;
    const reqStart = startDate;
    const reqEnd = endDate;
    this.range = { start: reqStart, end: reqEnd };
    // After a premium 403 only the server may say access is back, never the cache.
    const force = opts.force || this.premiumRequired;
    const cached = !force && planStore.covers(reqStart, reqEnd);
    if (cached && !this.premiumRequired) this.workouts = this.rangeRows(reqStart, reqEnd);
    this.isLoading = !cached;
    try {
      await planStore.ensureRange(reqStart, reqEnd, { force });
      if (generation !== this.fetchGeneration) return;
      this.loadError = false;
      this.premiumRequired = false;
      this.workouts = this.rangeRows(reqStart, reqEnd);
    } catch (error) {
      if (generation !== this.fetchGeneration) return;
      if (isPremiumRequired(error)) {
        // No plan access (trial ended, downgraded): no plan and no error banner.
        this.workouts = [];
        this.loadError = false;
        this.premiumRequired = true;
        return;
      }
      reportError(error, 'trainingStore.fetchWorkouts');
      this.loadError = true;
    } finally {
      if (generation === this.fetchGeneration) {
        this.isLoading = false;
      }
    }
  }

  async injectAIWorkout(workout: Workout) {
    this.pendingWrites++;
    try {
      await this.injectAIWorkoutUnguarded(workout);
    } finally {
      this.pendingWrites--;
    }
  }

  private async injectAIWorkoutUnguarded(workout: Workout) {
    const idx = this.workouts.findIndex((w) => w.id === workout.id);
    const next = idx >= 0 ? this.workouts.toSpliced(idx, 1, workout) : [...this.workouts, workout];
    this.workouts = dedupeWorkoutsById(next).slice().sort(sortByDateThenTitle);

    // Throws ApiError on failure (see lib/apiError.ts); the optimistic copy stays until the next fetch.
    // (api.saveWorkout marks the shared plan cache stale.)
    const saved = await api.saveWorkout(workout).finally(() => planStore.invalidate());
    if (saved?.id && saved.id !== workout.id) {
      const j = this.workouts.findIndex((w) => w.id === workout.id);
      if (j >= 0) {
        this.workouts = dedupeWorkoutsById(
          this.workouts.toSpliced(j, 1, saved),
        )
          .slice()
          .sort(sortByDateThenTitle);
      }
    }
  }

  /*
   * Write methods follow the app-wide convention (lib/apiError.ts): resolve when the write
   * landed, throw an ApiError with a user-facing message when it didn't.
   */

  /**
   * Moves planned sessions to new dates (Move = one change, Swap = two that trade days),
   * saving each through the training-plans API, then refreshes the given range.
   * If a save fails, the ones already saved are put back on their old dates (so a half-done
   * swap never leaves two sessions on one day), the range is refreshed, and it throws.
   */
  async rescheduleWorkouts(
    changes: { id: string; date: string }[],
    rangeStartIso: string,
    rangeEndIso: string
  ): Promise<void> {
    const originals = changes.map((c) => this.workouts.find((w) => w.id === c.id));
    if (originals.some((w) => !w)) {
      throw new ApiError("Couldn't find that session. Refresh and try again.", 0);
    }
    const done: Workout[] = [];
    let failure: unknown = null;
    for (let i = 0; i < changes.length; i++) {
      const current = originals[i]!;
      try {
        await api.saveWorkout({ ...current, date: changes[i].date });
        done.push(current);
      } catch (e) {
        failure = e;
        break;
      }
    }
    if (failure) {
      // Best-effort rollback of the saves that went through.
      for (const w of done.reverse()) {
        await api.saveWorkout(w).catch(() => {});
      }
    }
    planStore.invalidate();
    await this.fetchWorkouts(rangeStartIso, rangeEndIso, { force: true });
    if (failure) throw failure;
  }

  /** Marks a planned session done (or not done); refreshes the range. Throws ApiError on failure. */
  async setCompleted(id: string, completed: boolean, rangeStartIso: string, rangeEndIso: string): Promise<void> {
    const current = this.workouts.find((w) => w.id === id);
    if (!current) throw new ApiError("Couldn't find that session. Refresh and try again.", 0);
    // Optimistic, so the toggle answers at once; the refetch below settles it.
    this.pendingWrites++;
    this.workouts = this.workouts.map((w) => (w.id === id ? { ...w, completed } : w));
    try {
      await api.saveWorkout({ ...current, completed });
    } finally {
      this.pendingWrites--;
      planStore.invalidate();
      await this.fetchWorkouts(rangeStartIso, rangeEndIso, { force: true });
    }
  }

  /** Saves a manually edited planned session; refreshes the range. Throws ApiError (and rolls back) on failure. */
  async updateWorkout(workout: Workout, rangeStartIso: string, rangeEndIso: string): Promise<void> {
    const before = this.workouts;
    this.pendingWrites++;
    this.workouts = this.workouts.map((w) => (w.id === workout.id ? workout : w));
    try {
      await api.saveWorkout(workout);
    } catch (e) {
      this.workouts = before;
      throw e;
    } finally {
      this.pendingWrites--;
      planStore.invalidate();
      await this.fetchWorkouts(rangeStartIso, rangeEndIso, { force: true });
    }
  }

  /** Removes a planned session; refreshes the range. Throws ApiError on failure. */
  async deleteTrainingPlan(planId: string, rangeStartIso: string, rangeEndIso: string): Promise<void> {
    try {
      await api.deleteTrainingPlan(planId);
    } finally {
      planStore.invalidate();
    }
    await this.fetchWorkouts(rangeStartIso, rangeEndIso, { force: true });
  }
}

export const trainingStore = new TrainingState();
