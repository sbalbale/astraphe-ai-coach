/**
 * Today's "How hard was it?" prompt: which of today's workouts still need a session RPE,
 * and which ones the athlete waved off with "Not now". Dismissals live in localStorage,
 * one entry per user (keyed by the cache owner), so a shared device never shows one
 * account's choices to another.
 */
import { getCacheOwner, removeStorageKeysWithPrefix } from '$lib/stores/cacheOwner';
import { localDay } from './localDay';
import { workoutEffort } from './manualWorkout';

const PREFIX = 'astraphe:rpe-prompt-dismissed:';
/** Dismissals only matter for today's workouts; keep a couple of days, then forget them. */
const KEEP_MS = 3 * 24 * 60 * 60 * 1000;

/** Workout id -> when it was dismissed (ms). */
export type RpeDismissals = Record<string, number>;

function storageKey(): string | null {
  const owner = getCacheOwner();
  return owner ? `${PREFIX}${owner}` : null;
}

function startMs(w: Record<string, any>): number {
  const t = new Date(w?.started_at ?? '').getTime();
  return Number.isFinite(t) ? t : 0;
}

/**
 * Workouts that started on `todayIso` (device-local day), have no RPE, aren't HR-detected
 * guesses and weren't dismissed: oldest first.
 */
export function rpePromptQueue(
  workouts: Record<string, any>[] | null | undefined,
  todayIso: string,
  dismissed: Iterable<string> = []
): Record<string, any>[] {
  const skip = new Set(Array.from(dismissed, String));
  return (workouts ?? [])
    .filter(
      (w) =>
        w?.id != null &&
        !w.detected &&
        localDay(w.started_at) === todayIso &&
        workoutEffort(w) == null &&
        // A user (or coach) who cleared the effort chose not to rate it: don't ask again.
        w.rpe_source !== 'user' &&
        w.rpe_source !== 'coach' &&
        !skip.has(String(w.id))
    )
    .sort((a, b) => startMs(a) - startMs(b));
}

/** The signed-in user's dismissals (expired ones dropped); empty while the user is unknown. */
export function loadRpeDismissals(now = Date.now()): RpeDismissals {
  const key = storageKey();
  if (!key || typeof localStorage === 'undefined') return {};
  try {
    const parsed = JSON.parse(localStorage.getItem(key) ?? '{}');
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) return {};
    const out: RpeDismissals = {};
    for (const [id, at] of Object.entries(parsed)) {
      if (typeof at === 'number' && now - at < KEEP_MS) out[id] = at;
    }
    return out;
  } catch {
    return {};
  }
}

/** Remember "Not now" for one workout. Returns the updated dismissals (unchanged while the user is unknown). */
export function dismissRpePrompt(workoutId: string, now = Date.now()): RpeDismissals {
  const key = storageKey();
  const current = loadRpeDismissals(now);
  if (!key) return current;
  const next = { ...current, [String(workoutId)]: now };
  try {
    localStorage.setItem(key, JSON.stringify(next));
  } catch {
    // Storage full or blocked: the prompt just comes back next time.
  }
  return next;
}

/** Every user's dismissals (sign-out or account switch). */
export function clearAllRpeDismissals(): void {
  removeStorageKeysWithPrefix([PREFIX]);
}
