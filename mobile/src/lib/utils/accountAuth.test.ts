import { describe, expect, it } from 'vitest';
import {
  emailChangeErrorMessage,
  hasPassword,
  isWrongPassword,
  looksLikeEmail,
  passwordChangeErrorMessage,
  sameEmail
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
