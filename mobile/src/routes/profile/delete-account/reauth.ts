/**
 * DELETE /v1/athlete needs a session that signed in within the last few minutes
 * (backend/app/dependencies.py get_recently_authenticated_user). Older sessions get a
 * 401 with this exact detail, which the delete screen turns into "confirm it's you".
 */
import { ApiError } from '$lib/apiError';

/** Must match REAUTH_REQUIRED_DETAIL in backend/app/dependencies.py. */
export const REAUTH_REQUIRED_DETAIL = "Confirm it's you again to continue.";

/** The backend refused because this session signed in too long ago. */
export function isReauthRequired(e: unknown): boolean {
  return e instanceof ApiError && e.status === 401 && e.message === REAUTH_REQUIRED_DETAIL;
}

export type DeleteProof = 'password' | 'code' | 'none';

/**
 * How this account proves it's the owner right before deleting. Email accounts use their
 * password (or a code, see the page); any other account with an email address uses an
 * emailed code; an account with no email can't confirm here and must sign in again.
 */
export function initialProof(hasPasswordLogin: boolean, email: string): DeleteProof {
  if (!email) return 'none';
  return hasPasswordLogin ? 'password' : 'code';
}
