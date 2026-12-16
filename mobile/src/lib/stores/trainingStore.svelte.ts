import { format, isWithinInterval } from 'date-fns';
import { SvelteDate } from 'svelte/reactivity';
import type { Interval, Workout } from '../types/training';
import { api } from '../api';
import { ApiError, isPremiumRequired } from '../apiError';
import { compareWorkouts } from '../utils/sessionOrder';
import { reportError } from '$lib/clientLog';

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
    this.workouts = [];
    this.isLoading = false;
    this.loadError = false;
    this.premiumRequired = false;
    this.selectedDate = format(new SvelteDate(), 'yyyy-MM-dd');
  }

  async fetchWorkouts(startDate: string, endDate: string) {
    const generation = ++this.fetchGeneration;
    this.isLoading = true;
    const reqStart = startDate;
    const reqEnd = endDate;
    try {
      const realWorkouts = await api.getWorkoutsOrThrow(reqStart, reqEnd);
      if (generation !== this.fetchGeneration) return;
      this.loadError = false;
      this.premiumRequired = false;
      const filtered = dedupeWorkoutsById(realWorkouts || [])
        .filter((w) => withinInclusive(w.date, reqStart, reqEnd))
        .slice()
        .sort(sortByDateThenTitle);
      this.workouts = filtered;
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
    const idx = this.workouts.findIndex((w) => w.id === workout.id);
    const next = idx >= 0 ? this.workouts.toSpliced(idx, 1, workout) : [...this.workouts, workout];
    this.workouts = dedupeWorkoutsById(next).slice().sort(sortByDateThenTitle);

    // Throws ApiError on failure (see lib/apiError.ts); the optimistic copy stays until the next fetch.
    const saved = await api.saveWorkout(workout);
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
    await this.fetchWorkouts(rangeStartIso, rangeEndIso);
    if (failure) throw failure;
  }

  /** Marks a planned session done (or not done); refreshes the range. Throws ApiError on failure. */
  async setCompleted(id: string, completed: boolean, rangeStartIso: string, rangeEndIso: string): Promise<void> {
    const current = this.workouts.find((w) => w.id === id);
    if (!current) throw new ApiError("Couldn't find that session. Refresh and try again.", 0);
    // Optimistic, so the toggle answers at once; the refetch below settles it.
    this.workouts = this.workouts.map((w) => (w.id === id ? { ...w, completed } : w));
    try {
      await api.saveWorkout({ ...current, completed });
    } finally {
      await this.fetchWorkouts(rangeStartIso, rangeEndIso);
    }
  }

  /** Saves a manually edited planned session; refreshes the range. Throws ApiError (and rolls back) on failure. */
  async updateWorkout(workout: Workout, rangeStartIso: string, rangeEndIso: string): Promise<void> {
    const before = this.workouts;
    this.workouts = this.workouts.map((w) => (w.id === workout.id ? workout : w));
    try {
      await api.saveWorkout(workout);
    } catch (e) {
      this.workouts = before;
      throw e;
    } finally {
      await this.fetchWorkouts(rangeStartIso, rangeEndIso);
    }
  }

  /** Removes a planned session; refreshes the range. Throws ApiError on failure. */
  async deleteTrainingPlan(planId: string, rangeStartIso: string, rangeEndIso: string): Promise<void> {
    await api.deleteTrainingPlan(planId);
    await this.fetchWorkouts(rangeStartIso, rangeEndIso);
  }
}

export const trainingStore = new TrainingState();
