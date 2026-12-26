/**
 * "The plan changed" signal, kept apart from api.ts and the plan store so neither imports the
 * other: api.ts calls `notifyPlanChanged()` after every training-plans write, and the plan
 * store (planStore.svelte.ts) listens to drop its cached days.
 */
const listeners = new Set<() => void>();

export function onPlanChanged(fn: () => void): () => void {
  listeners.add(fn);
  return () => listeners.delete(fn);
}

export function notifyPlanChanged(): void {
  for (const fn of listeners) fn();
}
