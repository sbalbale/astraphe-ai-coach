import { api } from '$lib/api';
import { athleteStore } from '$lib/stores/athleteStore.svelte';
import { trainingStore } from '$lib/stores/trainingStore.svelte';
import { planStore } from '$lib/stores/planStore.svelte';
import { clearWorkoutPlanLinkCache } from '$lib/stores/workoutPlanLinkCache';
import { clearAllWorkoutDetailCache } from '$lib/stores/workoutDetailCache';
import { clearDashboardSummaryCache } from '$lib/stores/dashboardSummaryCache';
import { resetBodyDate } from '$lib/stores/bodyDate.svelte';
import { getStoredCacheOwner, setCacheOwner } from '$lib/stores/cacheOwner';
import { clearAllRpeDismissals } from '$lib/utils/rpePrompt';
import { forgetHealthKitDevice } from '$lib/integrations/healthSyncState';
import { clearBodyCache } from '$lib/stores/bodyCache';
import { garminConnection } from '$lib/stores/garminConnection.svelte';

/**
 * Forget everything that belongs to the signed-in user: stores, in-memory and
 * localStorage caches. Called whenever the signed-in user changes (sign-out, or a
 * different account on the same device), so nothing from the previous user is shown.
 */
export function clearUserScopedState(): void {
  athleteStore.reset();
  trainingStore.reset();
  planStore.reset();
  clearWorkoutPlanLinkCache();
  api.clearUserCaches();
  void clearAllWorkoutDetailCache();
  clearDashboardSummaryCache();
  clearAllRpeDismissals();
  resetBodyDate();
  forgetHealthKitDevice(); // Apple Health: the next account goes through its own explainer and window
  garminConnection.reset();
}

/**
 * A provider's data was deleted server-side (unlink): forget the caches built from the
 * athlete's workouts and health data, so the deleted rows don't stay on screen. The athlete
 * store drops its own datasets (athleteStore.unlinkIntegration).
 */
export function clearProviderDataCaches(): void {
  clearWorkoutPlanLinkCache();
  void clearAllWorkoutDetailCache();
  clearDashboardSummaryCache();
  clearBodyCache();
}

/**
 * Record who the per-user caches now belong to. When that isn't the user whose data is
 * stored on this device (a session that ended outside the app, then another account
 * signed in, or signed out), everything from the previous user is cleared first.
 * Returns true when it cleared.
 */
export function syncUserScope(uid: string | null): boolean {
  const stored = getStoredCacheOwner();
  if (stored === uid) {
    setCacheOwner(uid);
    return false;
  }
  clearUserScopedState();
  setCacheOwner(uid);
  return true;
}
