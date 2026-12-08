/**
 * Auth links that carry their own credentials (`?token_hash=…&type=…`, or a session in the
 * fragment from non-PKCE emails such as a resent sign-up link) work in any browser, so anyone
 * can send one. Opened as-is, a link for someone else's account would silently sign the
 * reader into it (login CSRF): whatever they then enter or sync goes to that account.
 *
 * So these links are first turned into a session on a separate client that stores nothing,
 * and the session is only applied to the app once the reader has seen which account it is:
 * - signed in as someone else: "This link is for x@y. Switch accounts?"
 * - signed out, and this browser didn't just ask for an email for that address: a confirm
 *   screen naming the account.
 * PKCE `?code=` links are unaffected: they only work in the browser that asked for them.
 */
import { createClient, type EmailOtpType, type Session, type SupabaseClient } from '@supabase/supabase-js';
import { supabase } from '$lib/supabase';
import { readPendingSignup } from '$lib/utils/accountAuth';

const PENDING_KEY = 'astraphe:pending-auth-email';
/** Email links expire after an hour (supabase/config.toml otp_expiry). */
const PENDING_TTL_MS = 60 * 60 * 1000;

let previewClient: SupabaseClient | null = null;

function preview(): SupabaseClient {
  if (previewClient) return previewClient;
  const url = import.meta.env.VITE_SUPABASE_URL || 'https://placeholder.supabase.co';
  const key = import.meta.env.VITE_SUPABASE_ANON_KEY || import.meta.env.VITE_SUPABASE_KEY || 'placeholder-key';
  const memory = new Map<string, string>();
  previewClient = createClient(url, key, {
    auth: {
      persistSession: false,
      autoRefreshToken: false,
      detectSessionInUrl: false,
      storageKey: 'astraphe-auth-link-preview',
      storage: {
        getItem: (k) => memory.get(k) ?? null,
        setItem: (k, v) => void memory.set(k, v),
        removeItem: (k) => void memory.delete(k)
      }
    }
  });
  return previewClient;
}

export type LinkResult =
  | { ok: true; session: Session }
  /** Accepted, but no session (first of two email-change links, or a confirm without login). */
  | { ok: true; session: null }
  | { ok: false };

/** Verify a `?token_hash=` link without signing this app in. */
export async function verifyTokenHashLink(tokenHash: string, type: EmailOtpType): Promise<LinkResult> {
  try {
    const { data, error } = await preview().auth.verifyOtp({ token_hash: tokenHash, type });
    if (error) return { ok: false };
    return { ok: true, session: data.session ?? null };
  } catch {
    return { ok: false };
  }
}

/** Check fragment tokens with the server (signature, live session) without applying them. */
export async function verifyFragmentTokens(access_token: string, refresh_token: string): Promise<LinkResult> {
  try {
    const { data, error } = await preview().auth.setSession({ access_token, refresh_token });
    if (error || !data.session) return { ok: false };
    return { ok: true, session: data.session };
  } catch {
    return { ok: false };
  }
}

/** Make the link's session the app's session (after the reader agreed, or it's theirs). */
export async function applyLinkSession(session: Session): Promise<boolean> {
  const { error } = await supabase.auth.setSession({
    access_token: session.access_token,
    refresh_token: session.refresh_token
  });
  return !error;
}

/** The reader said no: revoke the link's session on the server and forget it. */
export async function discardLinkSession(): Promise<void> {
  try {
    await preview().auth.signOut({ scope: 'local' });
  } catch {
    // best effort: the session was never stored anywhere
  }
}

// ---------------------------------------------------------------------------
// "This browser asked for an email for this address" marker
// ---------------------------------------------------------------------------

type Pending = { email: string; at: number };

function normEmail(email: string | null | undefined): string {
  return (email ?? '').trim().toLowerCase();
}

function readMarkers(): Pending[] {
  try {
    const raw = localStorage.getItem(PENDING_KEY);
    const list = raw ? (JSON.parse(raw) as Pending[]) : [];
    return Array.isArray(list) ? list.filter((p) => p && typeof p.email === 'string' && Number.isFinite(p.at)) : [];
  } catch {
    return [];
  }
}

/**
 * Call when this browser asks for a sign-up, resend or reset email. A link for that address
 * opened in this browser within the hour then signs in without the extra confirm step.
 */
export function markAuthEmailRequested(email: string, now = Date.now()): void {
  const e = normEmail(email);
  if (!e) return;
  try {
    const list = readMarkers().filter((p) => p.email !== e && now - p.at < PENDING_TTL_MS);
    list.push({ email: e, at: now });
    localStorage.setItem(PENDING_KEY, JSON.stringify(list.slice(-5)));
  } catch {
    // storage blocked: the link just shows the confirm step
  }
}

export function clearAuthEmailRequested(email: string): void {
  const e = normEmail(email);
  try {
    const list = readMarkers().filter((p) => p.email !== e);
    if (list.length) localStorage.setItem(PENDING_KEY, JSON.stringify(list));
    else localStorage.removeItem(PENDING_KEY);
  } catch {
    // ignore
  }
}

/** Did this browser recently ask for an auth email for this address? */
export function wasAuthEmailRequested(email: string | null | undefined, now = Date.now()): boolean {
  const e = normEmail(email);
  if (!e) return false;
  if (normEmail(readPendingSignup()?.email) === e) return true;
  return readMarkers().some((p) => p.email === e && now - p.at < PENDING_TTL_MS && p.at <= now);
}

// ---------------------------------------------------------------------------
// Decision
// ---------------------------------------------------------------------------

export type LinkDecision =
  /** Same account, or one this browser just asked an email for: apply it. */
  | 'apply'
  /** Signed in as someone else: ask before switching. */
  | 'switch'
  /** Signed out and not expected here: name the account and ask. */
  | 'confirm';

export function decideLinkSession(
  linkUser: { id: string; email?: string | null },
  currentUserId: string | null | undefined,
  now = Date.now()
): LinkDecision {
  if (currentUserId) return currentUserId === linkUser.id ? 'apply' : 'switch';
  return wasAuthEmailRequested(linkUser.email, now) ? 'apply' : 'confirm';
}
