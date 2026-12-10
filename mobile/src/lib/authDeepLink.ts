import { supabase } from '$lib/supabase';

export type AuthLinkTarget = '/auth/callback' | '/auth/reset-password';

/** Which auth screen an astraphe:// or https link is for, or null if it isn't one. */
export function authLinkTarget(url: URL): AuthLinkTarget | null {
  const path = url.host === 'auth' ? url.pathname : url.pathname.replace(/^\/auth/, '');
  if (path.startsWith('/callback')) return '/auth/callback';
  if (path.startsWith('/reset-password')) return '/auth/reset-password';
  return null;
}

/**
 * Turn a PKCE auth deep link (?code=) into a session: the code only works with the
 * verifier this app stored when it asked for the email. Returns false if the link had
 * no code or the exchange failed.
 *
 * Links that carry their own credentials (?token_hash=, or tokens in the fragment from
 * non-PKCE emails) are never applied here: anyone can send one, so they go to the auth
 * screen (authLinkForwardPath), which shows whose account it is first (lib/authLinkGuard).
 */
export async function sessionFromAuthLink(url: URL): Promise<boolean> {
  const code = url.searchParams.get('code');
  if (!code) return false;
  const { error } = await supabase.auth.exchangeCodeForSession(code);
  return !error;
}

/** The in-app path for an auth link, keeping its query and fragment for the auth screen. */
export function authLinkForwardPath(url: URL, target: AuthLinkTarget): string {
  return `${target}${url.search}${url.hash}`;
}
