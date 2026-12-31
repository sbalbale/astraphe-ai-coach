/**
 * athletes.privacy_settings (Profile -> Privacy). A small flat JSON object; the backend
 * reads each key where it is used:
 *   marketing            Resend audience sync (backend/app/routers/athlete.py)
 *   lock_screen_details  push text (backend/app/services/push.py lock_screen_text)
 *   memory_extraction    coach memory saves (backend/app/services/memory.py memory_saving_enabled)
 *
 * share_data ("Anonymous AI training") was removed: nothing ever read it. It is dropped
 * from what the page saves.
 */
export type PrivacySettings = {
  marketing: boolean;
  lock_screen_details: boolean;
  memory_extraction: boolean;
};

export type PrivacyKey = keyof PrivacySettings;

export const DEFAULT_PRIVACY_SETTINGS: PrivacySettings = {
  marketing: false,
  lock_screen_details: false,
  memory_extraction: true
};

/** Keys that are no longer used and are not saved back. */
const RETIRED_KEYS = new Set(['share_data']);

/**
 * The stored settings over the defaults. Unknown keys are kept (so a newer app's setting
 * survives a save from this one); retired keys and non-boolean values for known keys are not.
 */
export function mergePrivacySettings(stored: unknown): PrivacySettings & Record<string, unknown> {
  const out: Record<string, unknown> = { ...DEFAULT_PRIVACY_SETTINGS };
  if (stored && typeof stored === 'object' && !Array.isArray(stored)) {
    for (const [k, v] of Object.entries(stored as Record<string, unknown>)) {
      if (RETIRED_KEYS.has(k)) continue;
      if (k in DEFAULT_PRIVACY_SETTINGS) {
        if (typeof v === 'boolean') out[k] = v;
      } else {
        out[k] = v;
      }
    }
  }
  return out as PrivacySettings & Record<string, unknown>;
}

export type PrivacyRow = { key: PrivacyKey; title: string; desc: string };

export const NOTIFICATION_PRIVACY_ROWS: PrivacyRow[] = [
  {
    key: 'lock_screen_details',
    title: 'Show details on lock screen',
    desc: 'Off: notifications only say what is waiting, like "Your readiness is ready" or "Your coach replied". On: they show your readiness score, today\'s session and the start of the coach\'s message, which anyone who sees your screen can read.'
  }
];

export const COACH_MEMORY_ROWS: PrivacyRow[] = [
  {
    key: 'memory_extraction',
    title: 'Coach memory',
    desc: 'Let the coach save short notes from your chats, like injuries, goals and races, to use in later conversations. Off: no new notes are saved. Notes already saved stay until you delete them or your account.'
  }
];

export const EMAIL_ROWS: PrivacyRow[] = [
  { key: 'marketing', title: 'Product updates', desc: 'Occasional emails about new features.' }
];

/**
 * Where the athlete sees their coach memories. There is no memory list screen yet (U5 adds
 * one; point this at it when it lands), so this opens the coach chat, where the athlete can
 * ask what the coach remembers.
 */
export const MEMORIES_HREF = '/chat';
