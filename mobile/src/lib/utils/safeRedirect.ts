import { isProfileComplete } from './profile';

/**
 * Where to go after signing in. Only same-origin, in-app paths are honoured: never an
 * absolute URL, a protocol-relative `//host`, or `/\host` (browsers read that as //host).
 * Auth screens are refused too, so a redirect can't loop back to sign-in.
 */
export function safeRedirectPath(raw: string | null | undefined, origin: string, fallback = '/dashboard'): string {
  if (!raw || !raw.startsWith('/') || raw.startsWith('//') || raw.includes('\\')) return fallback;
  try {
    const u = new URL(raw, origin);
    if (u.origin !== origin) return fallback;
    // Dot segments can normalize into `//host` (`/.//evil.com`, `/a/..//evil.com`).
    if (u.pathname.startsWith('//') || u.pathname.startsWith('/\\')) return fallback;
    if (u.pathname === '/auth' || u.pathname.startsWith('/auth/')) return fallback;
    return u.pathname + u.search + u.hash;
  } catch {
    return fallback;
  }
}

/** /auth/signin, carrying the page the visitor asked for (left out for the home pages). */
export function signInPathFor(pathname: string, search = ''): string {
  if (!pathname || pathname === '/' || pathname === '/dashboard' || pathname.startsWith('/auth')) {
    return '/auth/signin';
  }
  return `/auth/signin?redirect=${encodeURIComponent(pathname + search)}`;
}

/**
 * Where a sign-in ends up: onboarding when the profile loaded and isn't set up yet (the
 * same rule the layout uses when a signed-in user opens an auth page), otherwise the
 * requested page. A profile that failed to load (null) never sends a set-up account to
 * onboarding.
 */
export function postSignInPath(
  profile: Record<string, unknown> | null | undefined,
  rawRedirect: string | null | undefined,
  origin: string
): string {
  if (profile != null && !isProfileComplete(profile)) return '/onboarding';
  return safeRedirectPath(rawRedirect, origin);
}
