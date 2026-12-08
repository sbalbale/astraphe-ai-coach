import { describe, expect, it } from 'vitest';
import {
  emailChangeErrorMessage,
  hasPassword,
  isWrongPassword,
  looksLikeEmail,
  passwordChangeErrorMessage,
  sameEmail,
  accountGoneReason,
  authErrorMessage,
  clearPendingSignup,
  isAlreadyRegistered,
  isEmailNotConfirmed,
  newPasswordProblem,
  normalizeOtp,
  readPendingSignup,
  resendWaitSeconds,
  retryAfterSeconds,
  RESEND_COOLDOWN_S,
  savePendingSignup
} from './accountAuth';

describe('hasPassword', () => {
  it('is true for email accounts', () => {
    expect(hasPassword({ app_metadata: { provider: 'email', providers: ['email'] }, identities: [] })).toBe(true);
    expect(hasPassword({ app_metadata: { providers: ['google', 'email'] } } as never)).toBe(true);
  });
  it('is false for accounts that only sign in through another provider', () => {
    expect(hasPassword({ app_metadata: { provider: 'google', providers: ['google'] } } as never)).toBe(false);
    expect(hasPassword({ app_metadata: {}, identities: [{ provider: 'apple' }] } as never)).toBe(false);
  });
  it('is false with no user, true when nothing says otherwise', () => {
    expect(hasPassword(null)).toBe(false);
    expect(hasPassword({ app_metadata: {} } as never)).toBe(true);
  });
});

describe('email helpers', () => {
  it('checks shape and compares case-insensitively', () => {
    expect(looksLikeEmail('a@b.co')).toBe(true);
    expect(looksLikeEmail('a@b')).toBe(false);
    expect(looksLikeEmail('a b@c.de')).toBe(false);
    expect(sameEmail(' Ana@X.com ', 'ana@x.com')).toBe(true);
  });
});

describe('error messages', () => {
  it('maps email change errors', () => {
    expect(emailChangeErrorMessage({ code: 'email_exists', message: 'x' })).toMatch(/already used/);
    expect(emailChangeErrorMessage({ status: 429, message: 'email rate limit exceeded' })).toMatch(/Too many/);
    expect(emailChangeErrorMessage({ code: 'email_address_invalid', message: 'x' })).toMatch(/doesn't look right/);
  });
  it('maps password change errors', () => {
    expect(passwordChangeErrorMessage({ code: 'same_password', message: 'x' })).toMatch(/different/);
    expect(passwordChangeErrorMessage({ code: 'weak_password', message: 'Password should be at least 8 characters.' })).toBe(
      'Password should be at least 8 characters.'
    );
  });
  it('recognises a wrong current password', () => {
    expect(isWrongPassword({ code: 'invalid_credentials', message: 'Invalid login credentials' })).toBe(true);
    expect(isWrongPassword({ message: 'Failed to fetch' })).toBe(false);
  });
});

describe('sign-in / sign-up messages', () => {
  it('maps GoTrue strings to plain messages', () => {
    expect(authErrorMessage({ message: 'Invalid login credentials', code: 'invalid_credentials' })).toMatch(/don't match/);
    expect(authErrorMessage({ message: 'Token has expired or is invalid', code: 'otp_expired' })).toMatch(/wrong or has expired/);
    expect(authErrorMessage({ message: 'email rate limit exceeded', status: 429 })).toMatch(/Too many attempts/);
    expect(authErrorMessage({ message: 'For security purposes, you can only request this after 42 seconds.' })).toBe(
      'Wait 42 seconds, then try again.'
    );
    expect(authErrorMessage({ message: 'Email not confirmed', code: 'email_not_confirmed' })).toBe('Confirm your email first.');
    expect(authErrorMessage(null, 'fallback')).toBe('fallback');
  });
  it('recognises unconfirmed and duplicate accounts', () => {
    expect(isEmailNotConfirmed({ message: 'Email not confirmed' })).toBe(true);
    expect(isAlreadyRegistered({ message: 'User already registered' })).toBe(true);
    expect(isAlreadyRegistered({ code: 'user_already_exists' })).toBe(true);
    expect(isAlreadyRegistered({ message: 'Invalid login credentials' })).toBe(false);
  });
  it('reads the server cooldown', () => {
    expect(retryAfterSeconds({ message: 'you can only request this after 7 seconds' })).toBe(7);
    expect(retryAfterSeconds({ message: 'nope' })).toBeNull();
    expect(retryAfterSeconds(null)).toBeNull();
  });
});

describe('normalizeOtp', () => {
  it('keeps digits before limiting the length', () => {
    expect(normalizeOtp('462 321')).toBe('462321');
    expect(normalizeOtp('462-321-9')).toBe('462321');
    expect(normalizeOtp('ab12')).toBe('12');
  });
});

describe('newPasswordProblem', () => {
  it('refuses short and weak passwords, accepts Fair or better', () => {
    expect(newPasswordProblem('short')).toMatch(/at least 8/);
    expect(newPasswordProblem('12345678')).toMatch(/easy to guess/);
    expect(newPasswordProblem('abcdefgh')).toMatch(/easy to guess/);
    expect(newPasswordProblem('Abcdefg1')).toBeNull();
    expect(newPasswordProblem('correcthorsebattery')).toBeNull();
  });
});

describe('pending sign-up', () => {
  function memoryStore() {
    const m = new Map<string, string>();
    return {
      getItem: (k: string) => m.get(k) ?? null,
      setItem: (k: string, v: string) => void m.set(k, v),
      removeItem: (k: string) => void m.delete(k)
    };
  }
  it('saves, reads and clears the address waiting for a code', () => {
    const s = memoryStore();
    expect(readPendingSignup(s)).toBeNull();
    savePendingSignup({ email: 'a@b.co', name: 'Ana', sentAt: 1000 }, s);
    expect(readPendingSignup(s)).toEqual({ email: 'a@b.co', name: 'Ana', sentAt: 1000 });
    clearPendingSignup(s);
    expect(readPendingSignup(s)).toBeNull();
  });
  it('ignores broken entries', () => {
    const s = memoryStore();
    s.setItem('astraphe:pending-signup', '{not json');
    expect(readPendingSignup(s)).toBeNull();
    s.setItem('astraphe:pending-signup', JSON.stringify({ sentAt: 3 }));
    expect(readPendingSignup(s)).toBeNull();
  });
  it('counts down the resend cooldown', () => {
    expect(resendWaitSeconds(0, 5000)).toBe(0);
    expect(resendWaitSeconds(1000, 1000)).toBe(RESEND_COOLDOWN_S);
    expect(resendWaitSeconds(1000, 1000 + 59_500)).toBe(1);
    expect(resendWaitSeconds(1000, 1000 + 60_000)).toBe(0);
  });
});

describe('accountGoneReason', () => {
  it('signs out only when the user or session is gone', () => {
    expect(accountGoneReason({ code: 'user_not_found', message: 'User from sub claim in JWT does not exist', status: 403 })).toBe('account_gone');
    expect(accountGoneReason({ code: 'session_not_found', message: 'Session from session_id claim in JWT does not exist' })).toBe('session_ended');
    expect(accountGoneReason({ message: 'Auth session missing!' })).toBe('session_ended');
    expect(accountGoneReason({ message: 'Failed to fetch' })).toBeNull();
    expect(accountGoneReason({ message: 'Internal error', status: 500 })).toBeNull();
    expect(accountGoneReason(null)).toBeNull();
  });
});
