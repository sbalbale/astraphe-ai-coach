/**
 * Apple in-app purchase endpoints (backend/app/routers/billing_apple.py). Off on servers
 * without APPLE_IAP_* configured: getAppleStatus() then returns APPLE_OFF and the iOS app
 * shows no purchase button. Every helper throws `ApiError` on failure.
 */
import { getAuthHeaders } from '$lib/apiAuth';
import { ApiError, apiErrorFrom, OFFLINE } from '$lib/apiError';
import { validFounding, type BillingPlanId, type FoundingInfo, type WebSubscription } from '$lib/api/billing';

const VITE_API_URL = import.meta.env.VITE_API_URL;
const API_URL = VITE_API_URL && VITE_API_URL !== 'undefined' ? VITE_API_URL : 'http://localhost:8000';

export type AppleProduct = { plan: BillingPlanId; product_id: string };

export type AppleSubscription = WebSubscription & { manage_url?: string };

export type AppleStatus = {
  enabled: boolean;
  products: AppleProduct[];
  /** The founding-member product's spots, present only while this account can still buy one. */
  founding: FoundingInfo | null;
  /** The user id; StoreKit's appAccountToken, so the server can link the purchase. */
  app_account_token: string;
  subscription: AppleSubscription | null;
  manage_url: string;
  terms_url: string;
  /** Version of the auto-renewal terms the consent box agrees to. */
  terms_version: string;
  /** Set when the server allows the US-only "Subscribe on the web" link. */
  web_subscribe_url: string | null;
};

export const APPLE_OFF: AppleStatus = {
  enabled: false,
  products: [],
  founding: null,
  app_account_token: '',
  subscription: null,
  manage_url: 'https://apps.apple.com/account/subscriptions',
  terms_url: '',
  terms_version: '',
  web_subscribe_url: null
};

export type AppleSyncResult = {
  linked: number;
  ignored: number;
  conflicts: number;
  subscription: AppleSubscription | null;
  tier: string | null;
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

export async function getAppleStatus(): Promise<AppleStatus> {
  const r = await request<Partial<AppleStatus> | null>(
    'GET',
    '/v1/billing/apple/status',
    undefined,
    "Couldn't load subscription options. Try again."
  );
  if (!r?.enabled || !r.app_account_token) return APPLE_OFF;
  const founding = validFounding(r.founding);
  return {
    enabled: true,
    products: Array.isArray(r.products)
      ? r.products.filter(
          (p) =>
            p &&
            p.product_id &&
            (p.plan === 'monthly' || p.plan === 'annual' || (p.plan === 'founding' && founding !== null))
        )
      : [],
    founding,
    app_account_token: r.app_account_token,
    subscription: r.subscription ?? null,
    manage_url: r.manage_url || APPLE_OFF.manage_url,
    terms_url: r.terms_url ?? '',
    terms_version: r.terms_version ?? '',
    web_subscribe_url: r.web_subscribe_url || null
  };
}

/**
 * Send StoreKit 2 signed transactions (jwsRepresentation) to link them to this account.
 * After a purchase, pass the terms version the user consented to (the renewal checkbox).
 */
export async function syncAppleTransactions(signedTransactions: string[], termsVersion?: string): Promise<AppleSyncResult> {
  const r = await request<AppleSyncResult | null>(
    'POST',
    '/v1/billing/apple/transactions',
    {
      signed_transactions: signedTransactions.slice(0, 20),
      ...(termsVersion ? { consent: true, terms_version: termsVersion } : {})
    },
    "Couldn't confirm your purchase. Try Restore Purchases in a moment."
  );
  return r ?? { linked: 0, ignored: 0, conflicts: 0, subscription: null, tier: null };
}
