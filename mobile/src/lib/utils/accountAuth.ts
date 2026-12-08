/**
 * Helpers for the account screens that talk to Supabase Auth directly (change email,
 * change password, delete account). Pure functions here; the screens do the calls.
 */
import type { User } from '@supabase/supabase-js';

/**
 * Whether the account signs in with a password. Supabase doesn't tell the client whether a
 * password is set, only which providers the account uses: an account with no "email"
 * provider (Google, Apple…) has none. Email accounts made by invite or magic link look the
 * same as password accounts; the change-password screen offers a reset email for them.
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
