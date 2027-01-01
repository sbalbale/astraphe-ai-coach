/**
 * Consent and age-gate logic shared by signup, the consent screen and Privacy settings.
 * The server keeps the record (athlete_consents, backend/app/routers/consents.py); this
 * module holds the wording, the checks and the bits kept on the device.
 */
import { ageBand, latestToday, type AgeBand } from '$lib/utils/profileValidation';

export type ConsentKind = 'terms' | 'privacy' | 'health_data' | 'ai_processing' | 'parental_consent' | 'us_resident';

/** The checkboxes. Terms and Privacy share one box (both documents are linked from it). */
export type ConsentChecks = {
  termsPrivacy: boolean;
  healthData: boolean;
  aiProcessing: boolean;
  usResident: boolean;
  parental: boolean;
};

export const EMPTY_CHECKS: ConsentChecks = {
  termsPrivacy: false,
  healthData: false,
  aiProcessing: false,
  usResident: false,
  parental: false
};

export const CONSENT_TEXT = {
  healthData:
    'I consent to Astraphe AI collecting and processing my health and fitness data (heart rate, HRV, sleep, weight, workouts, location routes) to provide coaching',
  aiProcessing:
    "I understand Astraphe AI uses an AI coach run on Astraphe AI's own servers; AI can be wrong and is not medical advice",
  usResident: 'I live in the United States',
  parental:
    'My parent or legal guardian has reviewed and agrees to the Terms on my behalf and consents to my use.',
  medicalDisclaimer:
    "Astraphe AI is not a medical device and doesn't give medical advice. Its coaching, scores and AI replies are for general fitness information only. Talk to a doctor before starting a new training program, and stop and get medical help if you feel unwell.",
  notEligible: "Sorry, you're not eligible to use Astraphe AI."
} as const;

/** The kinds a set of ticked boxes grants. */
export function kindsFromChecks(c: ConsentChecks, band: AgeBand | null): ConsentKind[] {
  const out: ConsentKind[] = [];
  if (c.termsPrivacy) out.push('terms', 'privacy');
  if (c.healthData) out.push('health_data');
  if (c.aiProcessing) out.push('ai_processing');
  if (c.usResident) out.push('us_resident');
  if (band === 'minor' && c.parental) out.push('parental_consent');
  return out;
}

export type ConsentFormErrors = Partial<Record<'dob' | 'termsPrivacy' | 'healthData' | 'aiProcessing' | 'usResident' | 'parental', string>>;

/** The element id of each field (ConsentFields.svelte), to focus the first problem. */
export const CONSENT_FIELD_IDS: Record<keyof ConsentFormErrors, string> = {
  dob: 'dob',
  termsPrivacy: 'consent-terms',
  healthData: 'consent-health',
  aiProcessing: 'consent-ai',
  usResident: 'consent-us',
  parental: 'consent-parental'
};

/**
 * Problems with the age and consent part of a form. `ineligible` means under the minimum
 * age: show the generic not-eligible screen, never a message naming the age. `needed`
 * limits the boxes checked to the kinds still missing (the re-consent screen); signup
 * needs them all.
 */
export function consentFormProblems(
  input: { dob: string; checks: ConsentChecks; needed?: readonly string[]; askDob?: boolean },
  today: string = latestToday()
): { errors: ConsentFormErrors; ineligible: boolean; band: AgeBand | null } {
  const errors: ConsentFormErrors = {};
  const askDob = input.askDob ?? true;
  const band = input.dob ? ageBand(input.dob, today) : null;
  if (askDob) {
    if (!input.dob) errors.dob = 'Enter your date of birth';
    else if (!/^\d{4}-\d{2}-\d{2}$/.test(input.dob)) errors.dob = 'Use the date picker to set it';
    else if (input.dob > today) errors.dob = "Date of birth can't be in the future";
    else if (Number(today.slice(0, 4)) - Number(input.dob.slice(0, 4)) > 110) errors.dob = 'Check the year';
  }
  if (band === 'under_minimum') return { errors: {}, ineligible: true, band };

  const need = (k: string) => !input.needed || input.needed.includes(k);
  const c = input.checks;
  if ((need('terms') || need('privacy')) && !c.termsPrivacy) errors.termsPrivacy = 'Required to create an account';
  if (need('health_data') && !c.healthData) errors.healthData = 'Required: coaching works from this data';
  if (need('ai_processing') && !c.aiProcessing) errors.aiProcessing = 'Required to use the coach';
  if (need('us_resident') && !c.usResident) errors.usResident = 'Astraphe AI is only available in the United States';
  if (band === 'minor' && !c.parental && (!input.needed || input.needed.includes('parental_consent') || askDob)) {
    errors.parental = 'A parent or guardian needs to agree';
  }
  return { errors, ineligible: false, band };
}

export type WithdrawableKind = 'health_data' | 'ai_processing';

/** What withdrawing means, shown before and after (Privacy settings). */
export const WITHDRAW_CONSEQUENCES: Record<WithdrawableKind, { title: string; message: string; off: string }> = {
  health_data: {
    title: 'Withdraw health data consent?',
    message:
      "Astraphe AI stops collecting your health and fitness data: your connected apps (Garmin, WHOOP and others) are disconnected and syncing stops. The AI coach and AI insights stop too, because they work from this data. Data already in your account stays until you delete it; to remove everything, delete your account in Privacy settings. You can give consent again at any time.",
    off: 'syncing, the coach and AI insights are off.'
  },
  ai_processing: {
    title: 'Withdraw AI processing consent?',
    message:
      "The AI coach and AI insights stop working, and your data is no longer sent to Astraphe AI's AI model. Your training data and scores stay. To remove everything, delete your account in Privacy settings. You can give consent again at any time.",
    off: 'the coach and AI insights are off.'
  }
};

// ---------------------------------------------------------------------------
// Not-eligible lock: after an under-minimum-age answer, signup shows the not-eligible
// screen for a while instead of the form, so the age can't just be re-entered.
// ---------------------------------------------------------------------------

const LOCK_KEY = 'astraphe:signup-ineligible-until';
export const INELIGIBLE_LOCK_MS = 24 * 60 * 60 * 1000;

export function markIneligible(now: number = Date.now()): void {
  try {
    localStorage.setItem(LOCK_KEY, String(now + INELIGIBLE_LOCK_MS));
  } catch {
    /* storage blocked */
  }
}

export function isIneligibleLocked(now: number = Date.now()): boolean {
  try {
    const until = Number(localStorage.getItem(LOCK_KEY));
    return Number.isFinite(until) && until > now;
  } catch {
    return false;
  }
}

// ---------------------------------------------------------------------------
// Answers given on the signup form, kept until the account has a session (after the
// emailed code or link) and the consent screen sends them. Kept on this device only.
// ---------------------------------------------------------------------------

const PENDING_KEY = 'astraphe:pending-signup-consent';
/** Older answers are asked again rather than sent. */
const PENDING_MAX_AGE_MS = 7 * 24 * 60 * 60 * 1000;

export type PendingConsent = { email: string; dob: string; kinds: ConsentKind[]; at: number };

export function savePendingConsent(p: Omit<PendingConsent, 'at'>, now: number = Date.now()): void {
  try {
    localStorage.setItem(PENDING_KEY, JSON.stringify({ ...p, email: p.email.trim().toLowerCase(), at: now }));
  } catch {
    /* storage blocked: the consent screen asks again */
  }
}

/** The saved answers for this address (case-insensitive), or null. */
export function readPendingConsent(email: string | null | undefined, now: number = Date.now()): PendingConsent | null {
  if (!email) return null;
  try {
    const raw = localStorage.getItem(PENDING_KEY);
    if (!raw) return null;
    const p = JSON.parse(raw) as PendingConsent;
    if (
      !p ||
      typeof p.email !== 'string' ||
      p.email !== email.trim().toLowerCase() ||
      typeof p.dob !== 'string' ||
      !Array.isArray(p.kinds) ||
      typeof p.at !== 'number' ||
      now - p.at > PENDING_MAX_AGE_MS
    ) {
      return null;
    }
    return p;
  } catch {
    return null;
  }
}

export function clearPendingConsent(): void {
  try {
    localStorage.removeItem(PENDING_KEY);
  } catch {
    /* ignore */
  }
}

// ---------------------------------------------------------------------------
// Server answers: 403 {detail: {code: "consent_required" | "not_eligible"}}. Any request
// can get one; the layout listens and routes to /consent or signs out.
// ---------------------------------------------------------------------------

export type ConsentSignal = 'consent_required' | 'not_eligible';

/** The code in a FastAPI error body, when it is one of ours. */
export function consentSignalFromBody(body: unknown): ConsentSignal | null {
  const detail = (body as { detail?: unknown } | null)?.detail;
  const code = (detail as { code?: unknown } | null)?.code;
  return code === 'consent_required' || code === 'not_eligible' ? code : null;
}

type Listener = (signal: ConsentSignal) => void;
const listeners = new Set<Listener>();

export function onConsentSignal(fn: Listener): () => void {
  listeners.add(fn);
  return () => listeners.delete(fn);
}

export function emitConsentSignal(signal: ConsentSignal): void {
  for (const fn of listeners) {
    try {
      fn(signal);
    } catch {
      /* a listener's failure isn't the caller's */
    }
  }
}

/** Look at a 403 response for a consent code (reads a clone; the caller can still read it). */
export async function checkResponseForConsentSignal(res: Response | undefined | null): Promise<void> {
  if (!res || res.status !== 403 || typeof res.clone !== 'function') return;
  try {
    const signal = consentSignalFromBody(await res.clone().json());
    if (signal) emitConsentSignal(signal);
  } catch {
    /* not JSON */
  }
}
