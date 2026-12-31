/**
 * Pre-permission explainer for push ("push primer"). The OS permission prompt can only be
 * shown once on iOS, so the app first says what notifications are for and asks; only a
 * tap on "Turn on notifications" shows the system prompt. "Not now" hides the explainer
 * for PUSH_PRIMER_SNOOZE_DAYS; push can always be turned on in Profile → Notifications.
 */
import type { PushSetupResult } from '$lib/services/pushNotifications';

export const PUSH_PRIMER_DISMISSED_KEY = 'astraphe.pushPrimer.dismissedAt';
export const PUSH_PRIMER_SNOOZE_DAYS = 30;

type KeyValueStore = Pick<Storage, 'getItem' | 'setItem'>;

function defaultStore(): KeyValueStore | null {
  try {
    return typeof localStorage === 'undefined' ? null : localStorage;
  } catch {
    return null; // storage blocked (private mode, sandboxed frame)
  }
}

/** True when "Not now" was tapped within the snooze window. */
export function pushPrimerSnoozed(now: number = Date.now(), store: KeyValueStore | null = defaultStore()): boolean {
  try {
    const at = Number(store?.getItem(PUSH_PRIMER_DISMISSED_KEY) ?? NaN);
    return Number.isFinite(at) && now - at >= 0 && now - at < PUSH_PRIMER_SNOOZE_DAYS * 86_400_000;
  } catch {
    return false;
  }
}

/** Show the explainer only when the OS hasn't been asked yet and it isn't snoozed. */
export function shouldShowPushPrimer(
  result: PushSetupResult | null | undefined,
  now: number = Date.now(),
  store: KeyValueStore | null = defaultStore()
): boolean {
  return result === 'needs-permission' && !pushPrimerSnoozed(now, store);
}

export function snoozePushPrimer(now: number = Date.now(), store: KeyValueStore | null = defaultStore()): void {
  try {
    store?.setItem(PUSH_PRIMER_DISMISSED_KEY, String(now));
  } catch {
    // best-effort: at worst the explainer shows again next session
  }
}

/**
 * "Turn on notifications": now show the OS prompt, then register if it was allowed.
 * Returns the setup result, or 'skipped' when the user declined in the OS prompt.
 */
export async function enablePushFromPrimer(): Promise<PushSetupResult> {
  const { requestPushPermission, initPushNotifications } = await import('$lib/services/pushNotifications');
  const granted = await requestPushPermission();
  if (!granted) return 'skipped';
  return initPushNotifications();
}
