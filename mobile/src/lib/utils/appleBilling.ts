/**
 * Disclosures next to the App Store purchase button: App Review Guideline 3.1.2 (title,
 * length, price, links to the Terms of Use and Privacy Policy) and the auto-renewal laws
 * (CA Bus. & Prof. Code 17602, NY GBL 527-a, ROSCA): price, frequency, that it renews until
 * cancelled, and how to cancel. Apple charges and bills, so cancellation is in the iPhone's
 * Settings, not in Astraphe AI.
 */
import type { BillingPlanId } from '$lib/api/billing';

export const APPLE_CANCEL_PATH = 'Settings › [your name] › Subscriptions';
export const APPLE_MANAGE_URL = 'https://apps.apple.com/account/subscriptions';

export function applePeriod(plan: BillingPlanId): 'month' | 'year' {
  return plan === 'annual' || plan === 'founding' ? 'year' : 'month';
}

export function applePlanName(plan: BillingPlanId): string {
  return plan === 'founding' ? 'Founding member' : plan === 'annual' ? 'Premium Annual' : 'Premium Monthly';
}

/** One sentence per entry, shown right above the button. `price` is StoreKit's priceString. */
export function appleRenewalTerms(plan: BillingPlanId, price: string): string[] {
  const per = applePeriod(plan);
  return [
    `${applePlanName(plan)}: ${price} per ${per} plus applicable tax, charged to your Apple ID when you confirm the purchase.`,
    `Your subscription renews automatically every ${per} at ${price} unless you turn off auto-renew at least 24 hours before the current period ends. Apple charges the renewal within the 24 hours before the period ends.`,
    `Manage or cancel anytime in ${APPLE_CANCEL_PATH} on your iPhone (Settings › Apple ID › Subscriptions). Cancelling stops future charges; you keep Premium until the end of the period you've paid for.`,
    'Apple handles payments and refunds under its own policies. Deleting your Astraphe AI account does not cancel an App Store subscription.',
    ...(plan === 'founding'
      ? ["Founding price, locked in for as long as this subscription stays active. If it ends, the founding price can't be restarted."]
      : [])
  ];
}

export function appleConsentLabel(plan: BillingPlanId, price: string): string {
  return `I agree that my subscription renews automatically and that Apple will charge ${price} plus tax every ${applePeriod(plan)} until I cancel.`;
}
