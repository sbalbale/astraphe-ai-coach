import { beforeEach, describe, expect, it, vi } from 'vitest';

const authMock = vi.hoisted(() => ({
  exchangeCodeForSession: vi.fn(),
  setSession: vi.fn()
}));
vi.mock('$lib/supabase', () => ({ supabase: { auth: authMock } }));

import { authLinkForwardPath, authLinkTarget, sessionFromAuthLink } from './authDeepLink';

beforeEach(() => {
  authMock.exchangeCodeForSession.mockReset().mockResolvedValue({ error: null });
  authMock.setSession.mockReset().mockResolvedValue({ error: null });
});

describe('auth deep links', () => {
  it('routes astraphe:// and https auth links', () => {
    expect(authLinkTarget(new URL('astraphe://auth/callback?code=x'))).toBe('/auth/callback');
    expect(authLinkTarget(new URL('astraphe://auth/reset-password?code=x'))).toBe('/auth/reset-password');
    expect(authLinkTarget(new URL('https://app.astrapheai.com/auth/callback#a=1'))).toBe('/auth/callback');
    expect(authLinkTarget(new URL('astraphe://connected?provider=whoop'))).toBeNull();
  });

  it('exchanges a PKCE code for a session', async () => {
    await expect(sessionFromAuthLink(new URL('astraphe://auth/callback?code=abc'))).resolves.toBe(true);
    expect(authMock.exchangeCodeForSession).toHaveBeenCalledWith('abc');
  });

  it('never signs in from fragment tokens or a token_hash (login CSRF)', async () => {
    const frag = new URL('astraphe://auth/callback#access_token=AT&refresh_token=RT&type=signup');
    await expect(sessionFromAuthLink(frag)).resolves.toBe(false);
    await expect(sessionFromAuthLink(new URL('astraphe://auth/callback?token_hash=h&type=magiclink'))).resolves.toBe(false);
    expect(authMock.setSession).not.toHaveBeenCalled();
  });

  it('forwards non-PKCE links to the auth screen with their query and fragment', () => {
    const frag = new URL('astraphe://auth/callback#access_token=AT&refresh_token=RT&type=signup');
    expect(authLinkForwardPath(frag, '/auth/callback')).toBe('/auth/callback#access_token=AT&refresh_token=RT&type=signup');
    const th = new URL('astraphe://auth/reset-password?token_hash=h&type=recovery');
    expect(authLinkForwardPath(th, '/auth/reset-password')).toBe('/auth/reset-password?token_hash=h&type=recovery');
  });

  it('reports links without credentials', async () => {
    await expect(sessionFromAuthLink(new URL('astraphe://auth/callback'))).resolves.toBe(false);
  });
});
