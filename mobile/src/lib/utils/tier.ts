export type AccountTier = 'free' | 'trial' | 'premium';

/** Matches backend app/services/tiers.py. */
export const TRIAL_DAYS = 14;

export function normalizeTier(value: unknown): AccountTier {
  const v = typeof value === 'string' ? value.trim().toLowerCase() : '';
  if (v === 'premium' || v === 'trial' || v === 'free') return v;
  return 'free';
}

function parseMs(value: unknown): number | null {
  if (typeof value !== 'string' || !value.trim()) return null;
  const ms = Date.parse(value);
  return Number.isFinite(ms) ? ms : null;
}

/** When a trial ends: app_metadata.trial_ends_at, else TRIAL_DAYS after signup. */
export function trialEndsAtMs(meta: Record<string, unknown> | undefined, createdAt: unknown): number | null {
  const explicit = parseMs(meta?.trial_ends_at);
  if (explicit != null) return explicit;
  const created = parseMs(createdAt);
  return created == null ? null : created + TRIAL_DAYS * 86_400_000;
}

/**
 * The tier the backend enforces: a trial past its end is free (the backend also
 * writes that back, but the session's app_metadata only updates on token refresh).
 */
export function effectiveTier(
  meta: Record<string, unknown> | undefined,
  createdAt: unknown,
  nowMs: number = Date.now()
): AccountTier {
  const tier = normalizeTier(meta?.tier);
  if (tier !== 'trial') return tier;
  const ends = trialEndsAtMs(meta, createdAt);
  return ends != null && nowMs >= ends ? 'free' : 'trial';
}

/** Premium features (coach, plan, AI analysis) are open to premium and to an active trial. */
export function hasPremiumAccess(tier: AccountTier): boolean {
  return tier === 'premium' || tier === 'trial';
}

/** Whole days left on a trial (rounded up, never negative), or null when there's no end date. */
export function trialDaysLeft(endsAtMs: number | null, nowMs: number = Date.now()): number | null {
  if (endsAtMs == null) return null;
  return Math.max(0, Math.ceil((endsAtMs - nowMs) / 86_400_000));
}

/** "Free", "Trial · 9d left" or "Premium": the tier badge on Profile and /upgrade. */
export function tierDisplayLabel(tier: AccountTier, endsAtMs: number | null, nowMs: number = Date.now()): string {
  if (tier === 'premium') return 'Premium';
  if (tier === 'free') return 'Free';
  const days = trialDaysLeft(endsAtMs, nowMs);
  return days == null ? 'Trial' : `Trial · ${days}d left`;
}

/**
 * Whether a free account can still start the one free trial, from the session's
 * app_metadata. The backend's /v1/account/upgrade-status is the authority; this is the
 * offline guess used until it answers. A trial counts as used when app_metadata says so
 * (trial_used, set for the signup trial too) or when there is any record of one.
 */
export function isTrialEligible(meta: Record<string, unknown> | undefined, tier: AccountTier): boolean {
  if (tier !== 'free') return false;
  if (meta?.trial_used === true) return false;
  if (normalizeTier(meta?.tier) === 'trial') return false; // an expired trial
  if (typeof meta?.trial_ends_at === 'string' && meta.trial_ends_at.trim()) return false;
  return true;
}

/** What /upgrade offers, from GET /v1/account/upgrade-status. */
export type UpgradeAction = 'none' | 'start-trial' | 'request' | 'requested';

export function upgradeAction(status: {
  tier: AccountTier;
  trial_eligible: boolean;
  premium_request: { status: string } | null;
}): UpgradeAction {
  if (hasPremiumAccess(status.tier)) return 'none';
  if (status.trial_eligible) return 'start-trial';
  if (status.premium_request?.status === 'pending') return 'requested';
  return 'request';
}
