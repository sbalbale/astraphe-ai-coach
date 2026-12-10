/**
 * Account tier endpoints used by /upgrade (backend/app/routers/account.py).
 * Every helper throws `ApiError` on failure (see lib/apiError.ts); show `e.message`.
 */
import { getAuthHeaders } from '$lib/apiAuth';
import { ApiError, apiErrorFrom, OFFLINE } from '$lib/apiError';
import type { AccountTier } from '$lib/utils/tier';

const VITE_API_URL = import.meta.env.VITE_API_URL;
const API_URL = VITE_API_URL && VITE_API_URL !== 'undefined' ? VITE_API_URL : 'http://localhost:8000';

export type PremiumRequestStatus = 'pending' | 'approved' | 'declined';

export type PremiumRequest = {
  id: string;
  status: PremiumRequestStatus;
  note: string | null;
  created_at: string;
  decided_at: string | null;
};

export type UpgradeStatus = {
  /** Effective tier: an expired trial is "free". */
  tier: AccountTier;
  /** Set only while on a trial. */
  trial_ends_at: string | null;
  /** A free account that has never had a trial. */
  trial_eligible: boolean;
  premium_request: PremiumRequest | null;
};

export type TrialResult = {
  tier: AccountTier;
  trial_ends_at: string | null;
  /** False when the trial was already running (the call is idempotent). */
  started: boolean;
};

/** Longest note the backend accepts with a premium request. */
export const PREMIUM_NOTE_MAX = 500;

async function request<T>(method: 'GET' | 'POST', path: string, body: unknown, fallback: string): Promise<T> {
  let res: Response;
  try {
    const headers = await getAuthHeaders(body !== undefined ? { 'Content-Type': 'application/json' } : {});
    res = await fetch(`${API_URL}${path}`, {
      method,
      headers,
      body: body !== undefined ? JSON.stringify(body) : undefined
    });
  } catch {
    throw new ApiError(OFFLINE, 0);
  }
  if (!res.ok) throw await apiErrorFrom(res, fallback);
  return (await res.json().catch(() => null)) as T;
}

/** Everything /upgrade needs: tier, trial end, trial eligibility and the latest request. */
export async function getUpgradeStatus(): Promise<UpgradeStatus> {
  const r = await request<Partial<UpgradeStatus> | null>(
    'GET',
    '/v1/account/upgrade-status',
    undefined,
    "Couldn't load your plan details. Try again."
  );
  return {
    tier: r?.tier === 'premium' || r?.tier === 'trial' ? r.tier : 'free',
    trial_ends_at: r?.trial_ends_at ?? null,
    trial_eligible: r?.trial_eligible === true,
    premium_request: r?.premium_request ?? null
  };
}

/**
 * Start the one free trial. 409 when it was already used or the account has Premium.
 * Refresh the session afterwards (authStore.refreshUser({ token: true })) so the JWT carries the tier.
 */
export async function startTrial(): Promise<TrialResult> {
  const r = await request<Partial<TrialResult> | null>(
    'POST',
    '/v1/account/trial',
    undefined,
    "Couldn't start the trial. Try again."
  );
  return {
    tier: r?.tier === 'premium' || r?.tier === 'trial' ? r.tier : 'free',
    trial_ends_at: r?.trial_ends_at ?? null,
    started: r?.started === true
  };
}

/** The latest premium request (any status), or null. */
export async function getPremiumRequest(): Promise<PremiumRequest | null> {
  const r = await request<{ request?: PremiumRequest | null } | null>(
    'GET',
    '/v1/account/premium-request',
    undefined,
    "Couldn't load your request. Try again."
  );
  return r?.request ?? null;
}

/** Ask for Premium. Repeating while one is pending returns that one (created: false). */
export async function requestPremium(note: string): Promise<{ created: boolean; request: PremiumRequest }> {
  const trimmed = note.trim().slice(0, PREMIUM_NOTE_MAX);
  const r = await request<{ created?: boolean; request?: PremiumRequest } | null>(
    'POST',
    '/v1/account/premium-request',
    trimmed ? { note: trimmed } : {},
    "Couldn't send the request. Try again."
  );
  if (!r?.request) throw new ApiError("Couldn't send the request. Try again.", 0);
  return { created: r.created === true, request: r.request };
}
