import { describe, expect, it } from 'vitest';
import { ApiError } from '$lib/apiError';
import { initialProof, isReauthRequired, REAUTH_REQUIRED_DETAIL } from './reauth';

describe('isReauthRequired', () => {
  it('matches the backend 401 for an old sign-in', () => {
    expect(isReauthRequired(new ApiError(REAUTH_REQUIRED_DETAIL, 401))).toBe(true);
  });
  it('ignores other failures', () => {
    expect(isReauthRequired(new ApiError('Invalid or expired token', 401))).toBe(false);
    expect(isReauthRequired(new ApiError(REAUTH_REQUIRED_DETAIL, 403))).toBe(false);
    expect(isReauthRequired(new Error(REAUTH_REQUIRED_DETAIL))).toBe(false);
    expect(isReauthRequired(null)).toBe(false);
  });
});

describe('initialProof', () => {
  it('asks password accounts for their password', () => {
    expect(initialProof(true, 'a@example.com')).toBe('password');
  });
  it('emails a code to accounts without a password login', () => {
    expect(initialProof(false, 'a@example.com')).toBe('code');
  });
  it('has no in-page proof for an account without an email', () => {
    expect(initialProof(false, '')).toBe('none');
    expect(initialProof(true, '')).toBe('none');
  });
});
