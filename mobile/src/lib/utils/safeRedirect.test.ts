import { describe, expect, it } from 'vitest';
import { safeRedirectPath, signInPathFor } from './safeRedirect';

const O = 'https://app.example.com';

describe('safeRedirectPath', () => {
  it('keeps in-app paths with their query and hash', () => {
    expect(safeRedirectPath('/plan?view=week', O)).toBe('/plan?view=week');
    expect(safeRedirectPath('/oauth/consent?authorization_id=abc#x', O)).toBe('/oauth/consent?authorization_id=abc#x');
  });
  it('refuses anything that could leave the app', () => {
    for (const bad of ['https://evil.com', '//evil.com', '/\\evil.com', 'evil.com', 'javascript:alert(1)', '', null, undefined]) {
      expect(safeRedirectPath(bad as string, O)).toBe('/dashboard');
    }
  });
  it('refuses auth screens (no loop back to sign-in)', () => {
    expect(safeRedirectPath('/auth/signin', O)).toBe('/dashboard');
    expect(safeRedirectPath('/auth', O, '/x')).toBe('/x');
  });
});

describe('signInPathFor', () => {
  it('carries the original path and query', () => {
    expect(signInPathFor('/plan', '?view=week')).toBe('/auth/signin?redirect=%2Fplan%3Fview%3Dweek');
  });
  it('leaves it out for home and auth pages', () => {
    expect(signInPathFor('/')).toBe('/auth/signin');
    expect(signInPathFor('/dashboard')).toBe('/auth/signin');
    expect(signInPathFor('/auth/reset-password')).toBe('/auth/signin');
  });
  it('round-trips through safeRedirectPath', () => {
    const p = signInPathFor('/weight', '?a=1&b=2');
    const raw = new URL(p, O).searchParams.get('redirect');
    expect(safeRedirectPath(raw, O)).toBe('/weight?a=1&b=2');
  });
});
