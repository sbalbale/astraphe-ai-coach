/**
 * Helpers for the account screens that talk to Supabase Auth directly (change email,
 * change password, delete account). Pure functions here; the screens do the calls.
 */
import type { User } from '@supabase/supabase-js';
import { MIN_PASSWORD_LENGTH, passwordStrength } from './passwordStrength';

/**
 * Whether the account signs in with a password. Supabase doesn't tell the client whether a
 * password is set, only which providers the account uses: an account with no "email"
 * provider (Google, Apple…) has none. Email accounts made by invite or magic link look the
 * same as password accounts, and that can't be fixed here: the user object GoTrue returns
 * to the client has no "has a password" field (only the admin API sees it). So the screens
 * that ask for the current password also offer an emailed alternative (change password: a
 * reset link; delete account: a sign-in code).
 */
export function hasPassword(user: Pick<User, 'app_metadata' | 'identities'> | null | undefined): boolean {
  if (!user) return false;
  const providers = (user.app_metadata as { providers?: unknown } | undefined)?.providers;
  if (Array.isArray(providers) && providers.length) return providers.includes('email');
  const ids = user.identities;
  if (Array.isArray(ids) && ids.length) return ids.some((i) => i.provider === 'email');
  const provider = (user.app_metadata as { provider?: unknown } | undefined)?.provider;
  return provider == null || provider === 'email';
}

/** Loose check before asking the server; it has the final word. */
export function looksLikeEmail(v: string): boolean {
  return /^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(v.trim());
}

export function sameEmail(a: string | null | undefined, b: string | null | undefined): boolean {
  return (a ?? '').trim().toLowerCase() === (b ?? '').trim().toLowerCase();
}

type AuthErrorLike = { message?: string; code?: string; status?: number } | null | undefined;

function text(e: AuthErrorLike): string {
  return `${e?.code ?? ''} ${e?.message ?? ''}`.toLowerCase();
}

/** A sign-in that failed because the password (or email) was wrong, not because of the network. */
export function isWrongPassword(e: AuthErrorLike): boolean {
  const t = text(e);
  return t.includes('invalid_credentials') || t.includes('invalid login credentials');
}

function isRateLimited(e: AuthErrorLike): boolean {
  const t = text(e);
  return e?.status === 429 || t.includes('rate limit') || t.includes('over_email_send_rate_limit') || t.includes('over_request_rate_limit');
}

/** Message for a failed supabase.auth.updateUser({ email }). */
export function emailChangeErrorMessage(e: AuthErrorLike): string {
  const t = text(e);
  if (isRateLimited(e)) return 'Too many emails sent. Wait a few minutes and try again.';
  if (t.includes('email_exists') || t.includes('already been registered') || t.includes('already registered')) {
    return 'That email is already used by another account.';
  }
  if (t.includes('email_address_invalid') || t.includes('invalid') || t.includes('validate email')) {
    return "That email address doesn't look right. Check it and try again.";
  }
  if (t.includes('fetch') || t.includes('network')) return "Couldn't reach the server. Check your connection and try again.";
  return e?.message || "Couldn't change your email. Try again.";
}

/** Message for a failed supabase.auth.updateUser({ password }). */
export function passwordChangeErrorMessage(e: AuthErrorLike): string {
  const t = text(e);
  if (isRateLimited(e)) return 'Too many attempts. Wait a few minutes and try again.';
  if (t.includes('same_password') || t.includes('different from the old')) {
    return 'Choose a password different from your current one.';
  }
  if (t.includes('weak_password') || t.includes('password should')) {
    return e?.message || 'Choose a stronger password.';
  }
  if (t.includes('reauthentication')) return 'Sign in again, then change your password.';
  if (t.includes('fetch') || t.includes('network')) return "Couldn't reach the server. Check your connection and try again.";
  return e?.message || "Couldn't change your password. Try again.";
}

// ---------------------------------------------------------------------------
// Sign-up / sign-in / code screens
// ---------------------------------------------------------------------------

/** Sign-in refused because the address was never confirmed. */
export function isEmailNotConfirmed(e: AuthErrorLike): boolean {
  const t = text(e);
  return t.includes('email_not_confirmed') || t.includes('email not confirmed');
}

/** Sign-up refused because the address already has an account. */
export function isAlreadyRegistered(e: AuthErrorLike): boolean {
  const t = text(e);
  return t.includes('user_already_exists') || t.includes('already registered') || t.includes('email_exists');
}

/** "…you can only request this after 42 seconds." → 42; null when the error doesn't say. */
export function retryAfterSeconds(e: AuthErrorLike): number | null {
  const m = /after (\d+) seconds?/i.exec(e?.message ?? '');
  return m ? Number(m[1]) : null;
}

/**
 * Plain message for a Supabase Auth error on the sign-in, sign-up, reset and code screens
 * (GoTrue's own strings are terse: "Token has expired or is invalid", "email rate limit
 * exceeded", "Invalid login credentials").
 */
export function authErrorMessage(e: AuthErrorLike, fallback = 'Something went wrong. Try again.'): string {
  const t = text(e);
  const wait = retryAfterSeconds(e);
  if (wait != null) return `Wait ${wait} seconds, then try again.`;
  if (isRateLimited(e)) return 'Too many attempts. Wait a few minutes and try again.';
  if (isWrongPassword(e)) return "That email and password don't match. Check them and try again.";
  if (isEmailNotConfirmed(e)) return 'Confirm your email first.';
  if (isAlreadyRegistered(e)) return 'An account with this email already exists.';
  if (t.includes('otp_expired') || t.includes('token has expired') || t.includes('invalid otp') || t.includes('token is invalid')) {
    return 'That code is wrong or has expired. Check it, or send a new one.';
  }
  if (t.includes('weak_password') || t.includes('password should')) return 'Choose a stronger password.';
  if (t.includes('email_address_invalid') || t.includes('unable to validate email')) {
    return "That email address doesn't look right. Check it and try again.";
  }
  if (t.includes('signup_disabled') || t.includes('signups not allowed')) return 'New accounts are closed right now.';
  if (t.includes('fetch') || t.includes('network')) return "Couldn't reach the server. Check your connection and try again.";
  return e?.message || fallback;
}

/** Digits only, at most `length` (a pasted "462 321" or "462-321" becomes "462321"). */
export function normalizeOtp(raw: string, length = 6): string {
  return (raw ?? '').replace(/\D/g, '').slice(0, length);
}

/**
 * The rule for every new password (sign-up, reset, change): at least MIN_PASSWORD_LENGTH
 * characters and "Fair" or better on the strength meter, so "12345678" and "abcdefgh" are
 * refused. Returns the message to show, or null when the password is fine.
 */
export function newPasswordProblem(pw: string): string | null {
  if (pw.length < MIN_PASSWORD_LENGTH) return `Use at least ${MIN_PASSWORD_LENGTH} characters`;
  if (passwordStrength(pw, MIN_PASSWORD_LENGTH).score < 2) {
    return 'Too easy to guess. Use 12 or more characters, or mix upper and lower case, numbers and symbols';
  }
  return null;
}

// ---------------------------------------------------------------------------
// Pending sign-up: the "Check your email" step survives a reload or the phone
// dropping the tab (sessionStorage, this tab only), and so does the resend cooldown.
// ---------------------------------------------------------------------------

export const RESEND_COOLDOWN_S = 60;
const PENDING_SIGNUP_KEY = 'astraphe:pending-signup';

export type PendingSignup = { email: string; name?: string; sentAt: number };

type StorageLike = Pick<Storage, 'getItem' | 'setItem' | 'removeItem'>;

function sessionStore(): StorageLike | null {
  try {
    return typeof sessionStorage === 'undefined' ? null : sessionStorage;
  } catch {
    return null;
  }
}

export function readPendingSignup(store: StorageLike | null = sessionStore()): PendingSignup | null {
  try {
    const raw = store?.getItem(PENDING_SIGNUP_KEY);
    if (!raw) return null;
    const p = JSON.parse(raw) as Partial<PendingSignup>;
    if (typeof p.email !== 'string' || !p.email) return null;
    return { email: p.email, name: typeof p.name === 'string' ? p.name : undefined, sentAt: Number(p.sentAt) || 0 };
  } catch {
    return null;
  }
}

export function savePendingSignup(p: PendingSignup, store: StorageLike | null = sessionStore()): void {
  try {
    store?.setItem(PENDING_SIGNUP_KEY, JSON.stringify(p));
  } catch {
    // storage blocked: the code step just won't survive a reload
  }
}

export function clearPendingSignup(store: StorageLike | null = sessionStore()): void {
  try {
    store?.removeItem(PENDING_SIGNUP_KEY);
  } catch {
    // ignore
  }
}

/** Whole seconds left before another code can be sent (0 = now). */
export function resendWaitSeconds(sentAt: number, now = Date.now(), cooldownS = RESEND_COOLDOWN_S): number {
  if (!sentAt) return 0;
  return Math.max(0, Math.ceil((sentAt + cooldownS * 1000 - now) / 1000));
}

// ---------------------------------------------------------------------------
// Account deleted or signed out elsewhere
// ---------------------------------------------------------------------------

export type SignedOutNotice = 'account_gone' | 'session_ended';

/**
 * Why Supabase Auth refused the user lookup, when it means this device should sign out:
 * the user no longer exists, or the session was revoked (signed out everywhere).
 * null for anything else (network, rate limit, server error).
 */
export function accountGoneReason(e: AuthErrorLike): SignedOutNotice | null {
  if (!e) return null;
  const t = text(e);
  if (t.includes('user_not_found') || /user .*does not exist/.test(t) || t.includes('user not found')) return 'account_gone';
  if (t.includes('session_not_found') || /session .*does not exist/.test(t) || t.includes('auth session missing')) return 'session_ended';
  return null;
}
