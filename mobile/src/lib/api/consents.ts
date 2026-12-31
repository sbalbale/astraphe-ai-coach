/**
 * Consent endpoints (backend/app/routers/consents.py). Every helper throws `ApiError` on
 * failure (see lib/apiError.ts); `e.code` carries the server's code when it sent one
 * ("not_eligible", "parental_consent_required", "consent_required").
 */
import { getAuthHeaders } from '$lib/apiAuth';
import { ApiError, apiErrorFrom, OFFLINE } from '$lib/apiError';
import { fetchWithRetry } from '$lib/fetchRetry';
import type { ConsentKind } from '$lib/consent';

const VITE_API_URL = import.meta.env.VITE_API_URL;
const API_URL = VITE_API_URL && VITE_API_URL !== 'undefined' ? VITE_API_URL : 'http://localhost:8000';

export type ConsentStatus = {
  required: { kind: ConsentKind; version: string }[];
  granted: { kind: ConsentKind; version: string; granted_at: string; source: string; current: boolean }[];
  /** Kinds still needed, plus "date_of_birth" when the profile has none. */
  missing: string[];
  complete: boolean;
  /** What the consent screen must ask before the app can be used (missing minus withdrawals). */
  blocking: string[];
  /** Kinds the user withdrew in Privacy settings. */
  withdrawn: ConsentKind[];
  needs_date_of_birth: boolean;
  age_band: 'minor' | 'adult' | null;
  withdrawable: ConsentKind[];
};

export type ConsentSource = 'signup' | 'onboarding' | 'reconsent' | 'settings';

async function request<T>(method: 'GET' | 'POST' | 'DELETE', path: string, body: unknown, fallback: string): Promise<T> {
  let res: Response;
  try {
    const headers = await getAuthHeaders(body !== undefined ? { 'Content-Type': 'application/json' } : {});
    res = await fetchWithRetry(`${API_URL}${path}`, {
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

export function getConsentStatus(): Promise<ConsentStatus> {
  return request<ConsentStatus>('GET', '/v1/consents', undefined, "Couldn't load your settings. Try again.");
}

export function grantConsents(input: { kinds: ConsentKind[]; source: ConsentSource; dateOfBirth?: string }): Promise<ConsentStatus> {
  const body: Record<string, unknown> = { kinds: input.kinds, source: input.source };
  if (input.dateOfBirth) body.date_of_birth = input.dateOfBirth;
  return request<ConsentStatus>('POST', '/v1/consents', body, "Couldn't save. Try again.");
}

export function withdrawConsent(kind: 'health_data' | 'ai_processing'): Promise<ConsentStatus> {
  return request<ConsentStatus>('DELETE', `/v1/consents/${encodeURIComponent(kind)}`, undefined, "Couldn't save. Try again.");
}
