/**
 * Web subscription endpoints (backend/app/routers/billing.py). Off on servers without
 * Stripe configured: getBillingStatus() then returns { enabled: false } and /upgrade keeps
 * the trial / premium request flow. Every helper throws `ApiError` on failure.
 */
import { getAuthHeaders } from '$lib/apiAuth';
import { ApiError, apiErrorFrom, OFFLINE } from '$lib/apiError';

const VITE_API_URL = import.meta.env.VITE_API_URL;
const API_URL = VITE_API_URL && VITE_API_URL !== 'undefined' ? VITE_API_URL : 'http://localhost:8000';

export type BillingPlanId = 'monthly' | 'annual' | 'founding';
export type BillingInterval = 'month' | 'year';

export type BillingPlan = {
  plan: BillingPlanId;
  amount_cents: number;
  currency: string;
  interval: BillingInterval;
};

export type WebSubscription = {
  provider: 'stripe' | 'apple';
  status: string;
  plan: BillingPlanId | null;
  interval: BillingInterval | null;
  amount_cents: number | null;
  currency: string | null;
  cancel_at_period_end: boolean;
  current_period_end: string | null;
  trial_end: string | null;
};

/** The founding-member plan's spots, present only while this account can still buy one. */
export type FoundingInfo = { limit: number; spots_left: number };

/** Who the payer acknowledgment says is paying: 'guardian' when the account holder is under 18. */
export type PayerAckRole = 'adult_or_guardian' | 'guardian';

export const PAYER_ACK_TEXT: Record<PayerAckRole, string> = {
  adult_or_guardian:
    "I'm 18 or older, or I'm the parent or guardian of this account holder and I agree to the Subscription Terms on their behalf.",
  guardian: "I'm the parent or guardian of this account holder and I agree to the Subscription Terms on their behalf."
};

export type BillingStatus = {
  enabled: boolean;
  plans: BillingPlan[];
  founding: FoundingInfo | null;
  payer_ack_role: PayerAckRole;
  payer_ack_text: string;
  /** Free days before the first charge for this account (0 = none). */
  trial_days: number;
  subscription: WebSubscription | null;
  terms_version: string;
  terms_url: string;
};

export const BILLING_OFF: BillingStatus = {
  enabled: false,
  plans: [],
  founding: null,
  payer_ack_role: 'adult_or_guardian',
  payer_ack_text: PAYER_ACK_TEXT.adult_or_guardian,
  trial_days: 0,
  subscription: null,
  terms_version: '',
  terms_url: ''
};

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

export async function getBillingStatus(): Promise<BillingStatus> {
  const r = await request<Partial<BillingStatus> | null>(
    'GET',
    '/v1/billing/status',
    undefined,
    "Couldn't load subscription options. Try again."
  );
  if (!r?.enabled) return BILLING_OFF;
  const founding = validFounding(r.founding);
  const role: PayerAckRole = r.payer_ack_role === 'guardian' ? 'guardian' : 'adult_or_guardian';
  return {
    enabled: true,
    plans: Array.isArray(r.plans)
      ? r.plans.filter(
          (p) => p && (p.interval === 'month' || p.interval === 'year') && (p.plan !== 'founding' || founding !== null)
        )
      : [],
    founding,
    payer_ack_role: role,
    payer_ack_text: typeof r.payer_ack_text === 'string' && r.payer_ack_text.trim() ? r.payer_ack_text : PAYER_ACK_TEXT[role],
    trial_days: typeof r.trial_days === 'number' && r.trial_days > 0 ? r.trial_days : 0,
    subscription: r.subscription ?? null,
    terms_version: r.terms_version ?? '',
    terms_url: r.terms_url ?? ''
  };
}

/** Founding spots from the server, or null when it isn't on offer (sold out, or already used). */
export function validFounding(raw: unknown): FoundingInfo | null {
  const f = raw as Partial<FoundingInfo> | null | undefined;
  if (!f || typeof f.spots_left !== 'number' || f.spots_left <= 0 || typeof f.limit !== 'number') return null;
  return { limit: f.limit, spots_left: f.spots_left };
}

/**
 * A Stripe Checkout URL. `consent` is the separate automatic-renewal checkbox; `payerAck` the
 * "I'm 18 or older, or the parent or guardian…" box next to it.
 */
export async function startCheckout(
  plan: BillingPlanId,
  consent: boolean,
  termsVersion: string,
  payerAck: boolean
): Promise<string> {
  const r = await request<{ url?: string } | null>(
    'POST',
    '/v1/billing/checkout',
    { plan, consent, payer_ack: payerAck, terms_version: termsVersion },
    "Couldn't start checkout. Try again."
  );
  if (!r?.url) throw new ApiError("Couldn't start checkout. Try again.", 0);
  return r.url;
}

/** A Stripe Customer Portal URL (update card, switch plan, cancel). */
export async function openBillingPortal(): Promise<string> {
  const r = await request<{ url?: string } | null>(
    'POST',
    '/v1/billing/portal',
    undefined,
    "Couldn't open subscription management. Try again."
  );
  if (!r?.url) throw new ApiError("Couldn't open subscription management. Try again.", 0);
  return r.url;
}
