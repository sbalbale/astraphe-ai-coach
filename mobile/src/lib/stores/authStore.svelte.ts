import { supabase } from '../supabase';
import { clearStoredAuthSession } from '../authStorage';
import { decodeJwtPayload } from '$lib/utils/jwt';
import { accountGoneReason, type SignedOutNotice } from '$lib/utils/accountAuth';
import type { User, Session } from '@supabase/supabase-js';

export type { SignedOutNotice };

// The expected Supabase URL for this environment
const EXPECTED_SUPABASE_URL = import.meta.env.VITE_SUPABASE_URL?.trim() ?? '';
const SUPABASE_ANON_KEY: string = import.meta.env.VITE_SUPABASE_ANON_KEY || import.meta.env.VITE_SUPABASE_KEY || '';
const VITE_API_URL = import.meta.env.VITE_API_URL;
const API_URL = VITE_API_URL && VITE_API_URL !== 'undefined' ? VITE_API_URL : 'http://localhost:8000';

import { effectiveTier, hasPremiumAccess, trialEndsAtMs, type AccountTier } from '$lib/utils/tier';

export type { AccountTier };

class AuthState {
  user = $state<User | null>(null);
  session = $state<Session | null>(null);
  loading = $state(true);

  get tier(): AccountTier {
    // Source of truth: Supabase Auth app_metadata.tier (free | trial | premium);
    // unknown/missing => free, and a trial past trial_ends_at is free.
    const meta = this.user?.app_metadata as Record<string, unknown> | undefined;
    return effectiveTier(meta, this.user?.created_at);
  }

  /** When the trial ends (ms), or null when not on a trial. */
  get trialEndsAt(): number | null {
    if (this.tier !== 'trial') return null;
    const meta = this.user?.app_metadata as Record<string, unknown> | undefined;
    return trialEndsAtMs(meta, this.user?.created_at);
  }

  /** Premium features (plan, coach, AI analysis): premium or an active trial. */
  get premium(): boolean {
    return hasPremiumAccess(this.tier);
  }

  get tierLabel(): 'FREE' | 'TRIAL' | 'PREMIUM' {
    const t = this.tier;
    if (t === 'premium') return 'PREMIUM';
    if (t === 'trial') return 'TRIAL';
    return 'FREE';
  }

  constructor() {
    this.init();
  }

  /** Apply session from sign-in/sign-up response (avoids Safari getSession race after login). */
  applySession(session: Session | null): void {
    this.session = session;
    this.user = session?.user ?? null;
    if (session) void this.hydrateUserFromServer();
  }

  /** Sync store from Supabase after sign-in / sign-up (before layout auth guards run). */
  async refreshSession(knownSession?: Session | null): Promise<Session | null> {
    if (knownSession) {
      this.applySession(knownSession);
      return knownSession;
    }
    try {
      const result = await Promise.race([
        supabase.auth.getSession(),
        new Promise<{ data: { session: null }; error: { message: string } }>((resolve) =>
          setTimeout(
            () => resolve({ data: { session: null }, error: { message: 'getSession timeout' } }),
            5000
          )
        ),
      ]);
      const { data, error } = result;
      if (error) {
        console.warn('[auth] refreshSession:', error.message);
        this.session = null;
        this.user = null;
        return null;
      }
      const session = data.session;
      this.applySession(session);
      return session;
    } catch (e) {
      console.warn('[auth] refreshSession failed', e);
      return null;
    }
  }

  private lastUserRefresh = 0;

  /**
   * Re-read the user (and so the tier) from the server. Use after a tier change
   * (trial started, premium approved, a "premium required" 403) or when the tab
   * becomes visible. `token: true` also refreshes the JWT, but only when its
   * app_metadata tier no longer matches the server's (the backend reads the tier from the
   * user record, the JWT copy only matters to code that decodes it).
   * `minIntervalMs` throttles repeat calls (e.g. on focus).
   *
   * Never signs the user out: supabase.auth.refreshSession() drops the session on any
   * non-retryable error, including a GoTrue 500, so the refresh goes straight to the token
   * endpoint and the new tokens are only stored (setSession) when it succeeded. Any failure
   * keeps the current session; the JWT then updates on the next normal refresh.
   */
  async refreshUser(opts: { token?: boolean; minIntervalMs?: number } = {}): Promise<void> {
    if (!this.session) return;
    const now = Date.now();
    if (opts.minIntervalMs && now - this.lastUserRefresh < opts.minIntervalMs) return;
    this.lastUserRefresh = now;
    await this.hydrateUserFromServer();
    if (opts.token && this.jwtTierStale()) await this.refreshTokenSafely();
  }

  /** The session's JWT carries a different tier / trial end than the server's user record. */
  private jwtTierStale(): boolean {
    const claims = this.session ? decodeJwtPayload(this.session.access_token) : null;
    const jwtMeta = ((claims as { app_metadata?: Record<string, unknown> } | null)?.app_metadata ?? {}) as Record<string, unknown>;
    const userMeta = (this.user?.app_metadata ?? {}) as Record<string, unknown>;
    return (jwtMeta.tier ?? null) !== (userMeta.tier ?? null) || (jwtMeta.trial_ends_at ?? null) !== (userMeta.trial_ends_at ?? null);
  }

  private async refreshTokenSafely(): Promise<void> {
    const refresh = this.session?.refresh_token;
    const base = EXPECTED_SUPABASE_URL.replace(/\/+$/, '');
    if (!refresh || !base) return;
    try {
      const res = await fetch(`${base}/auth/v1/token?grant_type=refresh_token`, {
        method: 'POST',
        headers: { apikey: SUPABASE_ANON_KEY, 'Content-Type': 'application/json' },
        body: JSON.stringify({ refresh_token: refresh })
      });
      if (!res.ok) {
        console.warn('[auth] token refresh refused', res.status);
        return;
      }
      const body = (await res.json()) as { access_token?: string; refresh_token?: string };
      if (!body.access_token || !body.refresh_token) return;
      const { data, error } = await supabase.auth.setSession({
        access_token: body.access_token,
        refresh_token: body.refresh_token
      });
      if (!error && data?.session) {
        this.session = data.session;
        this.user = data.session.user;
      }
    } catch (e) {
      console.warn('[auth] token refresh failed; keeping the current session', e);
    }
  }

  private async hydrateUserFromServer() {
    const token = this.session?.access_token ?? null;
    // `session.user` can be stale for app_metadata; fetch the canonical user object.
    try {
      const result = await Promise.race([
        supabase.auth.getUser(),
        new Promise<{ data: { user: null }; error: { message: string } }>((resolve) =>
          setTimeout(
            () => resolve({ data: { user: null }, error: { message: 'getUser timeout' } }),
            8000
          )
        ),
      ]);
      const { data, error } = result;
      // Only refresh the user we still have: this can resolve up to 8s later, after a
      // sign-out (which would bring the old user back with no session) or a switch.
      if (!error && data?.user) {
        if (this.session && this.user?.id === data.user.id) this.user = data.user;
      } else if (error) {
        console.warn('[auth] hydrateUserFromServer:', error.message);
        // A deleted account or revoked session: supabase-js has already signed this device
        // out; say why on the sign-in screen.
        if (accountGoneReason(error)) void this.noteSignedOut(error, token);
      }
    } catch (e) {
      console.warn('[auth] Failed to hydrate user from server', e);
    }
  }

  /**
   * A password-recovery link was turned into a session during this page load (PKCE code,
   * token_hash or a native deep link: supabase-js reports each as PASSWORD_RECOVERY).
   * The reset-password screen only lets you set a password without the current one when
   * this is set; being signed in isn't enough. It's recorded here, not on that screen,
   * because supabase-js exchanges the code while the app starts, before the screen exists.
   */
  passwordRecovery = $state(false);

  /** Call once the new password is saved (or the recovery is abandoned). */
  endPasswordRecovery(): void {
    this.passwordRecovery = false;
  }

  async init() {
    supabase.auth.onAuthStateChange((event, session) => {
      if (event === 'PASSWORD_RECOVERY' && session) this.passwordRecovery = true;
      else if (event === 'SIGNED_OUT') this.passwordRecovery = false;
      if (event === 'SIGNED_IN') this.signedOutNotice = null;
      this.session = session;
      this.user = session?.user ?? null;
      if (session && event !== 'USER_UPDATED') {
        void this.hydrateUserFromServer();
      }
    });

    try {
      const sessionRace = await Promise.race([
        supabase.auth.getSession(),
        new Promise<{ data: { session: null }; error: null }>((resolve) =>
          setTimeout(() => resolve({ data: { session: null }, error: null }), 12000)
        ),
      ]);
      const { data: { session } } = sessionRace;

      if (session) {
        const tokenPayload = this.parseJwt(session.access_token);
        const iss = tokenPayload?.iss;
        const issuer: string = typeof iss === 'string' ? iss : '';
        const isValidIssuer =
          !!EXPECTED_SUPABASE_URL && issuer.startsWith(EXPECTED_SUPABASE_URL);

        if (!isValidIssuer) {
          console.warn('[auth] Stale or misconfigured Supabase session — signing out');
          await supabase.auth.signOut();
          this.session = null;
          this.user = null;
          return;
        }
      }

      this.applySession(session);
    } catch (e) {
      console.warn('[auth] init failed', e);
      this.session = null;
      this.user = null;
    } finally {
      this.loading = false;
    }
  }

  private checkingAccount = false;

  /**
   * The API said the signed-in user's own profile doesn't exist (404) or refused the token
   * (401). Ask Supabase Auth whether the user is still there: when the account was deleted
   * (on another device) or its sessions were revoked, sign this device out and leave a
   * message for the sign-in screen, instead of showing empty "not set up" screens until
   * the token expires. Any other answer (network, a valid user) changes nothing.
   * Returns true when it signed out.
   */
  async handleMissingAccount(status?: number): Promise<boolean> {
    if (!this.session || this.checkingAccount) return false;
    this.checkingAccount = true;
    const token = this.session.access_token;
    try {
      const { data, error } = await supabase.auth.getUser();
      if (!error && data?.user) return false;
      if (!accountGoneReason(error)) return false;
      if (this.session) await this.signOut();
      if (status === 404) this.signedOutNotice = 'account_gone';
      else await this.noteSignedOut(error, token);
      return true;
    } catch {
      return false;
    } finally {
      this.checkingAccount = false;
    }
  }

  /**
   * Why this device was signed out behind the user's back, for the sign-in screen: the
   * account was deleted (on another device) or its sessions were revoked. Cleared when
   * the user signs in again.
   */
  signedOutNotice = $state<SignedOutNotice | null>(null);

  /**
   * GoTrue answers both a deleted account and a revoked session with "session not found",
   * so ask the API with the old token: a 404 for the profile means the account is gone.
   */
  private async noteSignedOut(error: { code?: string; message?: string } | null, token: string | null): Promise<void> {
    let reason = accountGoneReason(error);
    if (!reason) return;
    if (reason === 'session_ended' && token) {
      try {
        const res = await fetch(`${API_URL}/v1/athlete/profile`, { headers: { Authorization: `Bearer ${token}` } });
        if (res.status === 404) reason = 'account_gone';
      } catch {
        // offline: keep the plainer message
      }
    }
    if (!this.user) this.signedOutNotice = reason;
  }

  private parseJwt(token: string): Record<string, unknown> | null {
    return decodeJwtPayload(token);
  }

  async signOut(opts?: { timeoutMs?: number }) {
    const timeoutMs = typeof opts?.timeoutMs === 'number' && opts.timeoutMs > 0 ? opts.timeoutMs : 4000;

    // While the session is still valid, stop this device receiving the account's
    // notifications. Bounded so a slow network never blocks sign-out.
    try {
      const { unregisterPushToken } = await import('$lib/services/pushNotifications');
      await Promise.race([unregisterPushToken(), new Promise((r) => setTimeout(r, 1500))]);
    } catch {
      // best-effort
    }

    // Fail-open: clear local auth state immediately so UI/guards can transition
    // even if Supabase signOut hangs or the network is flaky.
    this.session = null;
    this.user = null;

    const timeout = new Promise<never>((_, reject) => {
      const id = setTimeout(() => {
        clearTimeout(id);
        reject(new Error('signOut timeout'));
      }, timeoutMs);
    });

    // supabase.auth.signOut() removes its stored session itself, except when it times out
    // or returns an error (e.g. network failure), when it keeps it. Then clear it here so
    // nothing is left in the Keychain/localStorage.
    let storedSessionMayRemain = false;
    try {
      const result = await Promise.race([supabase.auth.signOut(), timeout]);
      storedSessionMayRemain = !!result?.error;
    } catch (e) {
      storedSessionMayRemain = true;
      console.warn('[auth] signOut failed (local state already cleared)', e);
    }

    // Skip if the user has signed in again meanwhile: that would wipe the new session.
    if (storedSessionMayRemain && !this.session) {
      try {
        await clearStoredAuthSession();
      } catch {
        // best-effort
      }
    }
  }
}

export const authStore = new AuthState();
