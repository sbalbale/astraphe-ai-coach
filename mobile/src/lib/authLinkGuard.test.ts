import { beforeEach, describe, expect, it, vi } from 'vitest';

const previewAuth = vi.hoisted(() => ({
  verifyOtp: vi.fn(),
  setSession: vi.fn(),
  signOut: vi.fn()
}));
const mainAuth = vi.hoisted(() => ({ setSession: vi.fn() }));

vi.mock('@supabase/supabase-js', () => ({ createClient: () => ({ auth: previewAuth }) }));
vi.mock('$lib/supabase', () => ({ supabase: { auth: mainAuth } }));

import {
  applyLinkSession,
  clearAuthEmailRequested,
  decideLinkSession,
  discardLinkSession,
  markAuthEmailRequested,
  verifyFragmentTokens,
  verifyTokenHashLink,
  wasAuthEmailRequested
} from './authLinkGuard';
import { savePendingSignup } from './utils/accountAuth';

const B = { id: 'user-b', email: 'b@astraphe.test' };
const session = { access_token: 'AT', refresh_token: 'RT', user: B } as never;

beforeEach(() => {
  localStorage.clear();
  sessionStorage.clear();
  for (const m of [...Object.values(previewAuth), ...Object.values(mainAuth)]) m.mockReset();
});

describe('decideLinkSession', () => {
  it('asks before switching away from a different signed-in account', () => {
    expect(decideLinkSession(B, 'user-a')).toBe('switch');
  });
  it('applies a link for the account already signed in', () => {
    expect(decideLinkSession(B, 'user-b')).toBe('apply');
  });
  it('asks a signed-out reader to confirm an unexpected account', () => {
    expect(decideLinkSession(B, null)).toBe('confirm');
  });
  it('applies when this browser asked for an email for that address', () => {
    markAuthEmailRequested('B@astraphe.test ');
    expect(decideLinkSession(B, null)).toBe('apply');
    // ...but a different signed-in account still gets the switch prompt.
    expect(decideLinkSession(B, 'user-a')).toBe('switch');
  });
  it('accepts the pending sign-up kept by the sign-up screen', () => {
    savePendingSignup({ email: 'b@astraphe.test', sentAt: Date.now() });
    expect(decideLinkSession(B, null)).toBe('apply');
  });
});

describe('pending email marker', () => {
  it('expires after an hour', () => {
    const t = 1_000_000;
    markAuthEmailRequested('b@astraphe.test', t);
    expect(wasAuthEmailRequested('b@astraphe.test', t + 59 * 60_000)).toBe(true);
    expect(wasAuthEmailRequested('b@astraphe.test', t + 61 * 60_000)).toBe(false);
  });
  it('is cleared once used and never matches another address', () => {
    markAuthEmailRequested('b@astraphe.test');
    expect(wasAuthEmailRequested('c@astraphe.test')).toBe(false);
    clearAuthEmailRequested('b@astraphe.test');
    expect(wasAuthEmailRequested('b@astraphe.test')).toBe(false);
  });
  it('ignores corrupt storage', () => {
    localStorage.setItem('astraphe:pending-auth-email', '{nope');
    expect(wasAuthEmailRequested('b@astraphe.test')).toBe(false);
  });
});

describe('link verification never touches the app session', () => {
  it('verifies a token_hash on the side client', async () => {
    previewAuth.verifyOtp.mockResolvedValue({ data: { session }, error: null });
    await expect(verifyTokenHashLink('h', 'magiclink')).resolves.toEqual({ ok: true, session });
    expect(previewAuth.verifyOtp).toHaveBeenCalledWith({ token_hash: 'h', type: 'magiclink' });
    expect(mainAuth.setSession).not.toHaveBeenCalled();
  });
  it('reports a bad token_hash', async () => {
    previewAuth.verifyOtp.mockResolvedValue({ data: {}, error: new Error('otp_expired') });
    await expect(verifyTokenHashLink('h', 'magiclink')).resolves.toEqual({ ok: false });
  });
  it('checks fragment tokens on the side client', async () => {
    previewAuth.setSession.mockResolvedValue({ data: { session }, error: null });
    await expect(verifyFragmentTokens('AT', 'RT')).resolves.toEqual({ ok: true, session });
    expect(mainAuth.setSession).not.toHaveBeenCalled();
    previewAuth.setSession.mockResolvedValue({ data: { session: null }, error: new Error('bad jwt') });
    await expect(verifyFragmentTokens('AT', 'RT')).resolves.toEqual({ ok: false });
  });
  it('applies only on request, and discards by revoking the side session', async () => {
    mainAuth.setSession.mockResolvedValue({ error: null });
    await expect(applyLinkSession(session)).resolves.toBe(true);
    expect(mainAuth.setSession).toHaveBeenCalledWith({ access_token: 'AT', refresh_token: 'RT' });
    previewAuth.signOut.mockResolvedValue({ error: null });
    await discardLinkSession();
    expect(previewAuth.signOut).toHaveBeenCalledWith({ scope: 'local' });
  });
});
