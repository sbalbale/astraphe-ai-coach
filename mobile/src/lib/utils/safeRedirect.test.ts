import { describe, expect, it } from 'vitest';
import { postSignInPath, safeRedirectPath, signInPathFor } from './safeRedirect';

const O = 'https://app.example.com';

describe('safeRedirectPath', () => {
  it('keeps in-app paths with their query and hash', () => {
    expect(safeRedirectPath('/plan?view=week', O)).toBe('/plan?view=week');
    expect(safeRedirectPath('/oauth/consent?authorization_id=abc#x', O)).toBe('/oauth/consent?authorization_id=abc#x');
  });
  it('refuses dot-segment paths that normalize into //host', () => {
    for (const bad of ['/.//evil.com', '/%2e//evil.com', '/a/..//evil.com', '/./\\evil.com', '/a/../\\/evil.com']) {
      const out = safeRedirectPath(bad, O);
      expect(out).toBe('/dashboard');
      expect(out.startsWith('//') || out.startsWith('/\\')).toBe(false);
    }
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

describe('postSignInPath', () => {
  const complete = {
    sport_focus: ['run'], measurement_units: 'metric', time_format: '24h', date_of_birth: '1990-01-01',
    gender: 'male', weight_kg: 70, height_cm: 180
  };
  it('sends an account that is not set up to onboarding', () => {
    expect(postSignInPath({ sport_focus: ['run'] }, '/plan', O)).toBe('/onboarding');
  });
  it('goes to the requested page once set up', () => {
    expect(postSignInPath(complete, '/plan?view=week', O)).toBe('/plan?view=week');
    expect(postSignInPath(complete, null, O)).toBe('/dashboard');
  });
  it('never sends a profile that failed to load to onboarding', () => {
    expect(postSignInPath(null, '/plan', O)).toBe('/plan');
  });
});
