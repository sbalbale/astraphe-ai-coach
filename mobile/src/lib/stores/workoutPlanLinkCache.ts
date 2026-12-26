/**
 * WorkoutPlanPanel's per-workout cache (link summary + the linked session's intervals), kept
 * out of the component so sign-out / user switch can clear it (userSession.ts) without
 * pulling the panel into the layout bundle. A plan write anywhere clears it too.
 */
import type { WorkoutPlanLink } from '$lib/types/linking';
import type { Interval } from '$lib/types/training';
import { onPlanChanged } from '$lib/planEvents';

export type WorkoutPlanLinkEntry = { at: number; data: WorkoutPlanLink | null; structure: Interval[] };

/** A remount within this long shows the cached data without refetching. */
export const WORKOUT_PLAN_LINK_FRESH_MS = 30_000;

const cache = new Map<string, WorkoutPlanLinkEntry>();

export function getWorkoutPlanLink(workoutId: string): WorkoutPlanLinkEntry | undefined {
  return cache.get(workoutId);
}

export function setWorkoutPlanLink(workoutId: string, entry: WorkoutPlanLinkEntry): void {
  cache.set(workoutId, entry);
}

export function deleteWorkoutPlanLink(workoutId: string): void {
  cache.delete(workoutId);
}

/** Drop every cached link (after linking / unlinking elsewhere, a plan write, or sign-out). */
export function clearWorkoutPlanLinkCache(): void {
  cache.clear();
}

onPlanChanged(clearWorkoutPlanLinkCache);
