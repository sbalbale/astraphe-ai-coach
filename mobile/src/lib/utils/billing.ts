/**
 * Auto-renewal disclosures for /upgrade (CA Bus. & Prof. Code 17602, NY GBL 527-a, ROSCA):
 * price, billing frequency, that it renews until cancelled, how to cancel and, for a trial,
 * the date and amount of the first charge. Wording matches astrapheai.com/subscription-terms.
 */
import { format } from 'date-fns';
import type { BillingInterval, BillingPlan, BillingPlanId, FoundingInfo } from '$lib/api/billing';

export const CANCEL_PATH = 'Profile → Subscription → Manage subscription';

export function formatMoney(cents: number | null | undefined, currency = 'usd'): string {
  if (cents == null) return '';
  const value = (cents / 100).toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  return (currency || 'usd').toLowerCase() === 'usd' ? `$${value}` : `${value} ${currency.toUpperCase()}`;
}

export function planName(interval: BillingInterval | null | undefined): string {
  return interval === 'year' ? 'Premium Annual' : interval === 'month' ? 'Premium Monthly' : 'Premium';
}

/** The plan's name on /upgrade: the founding plan by name, the others by billing period. */
export function planLabel(p: Pick<BillingPlan, 'plan' | 'interval'>): string {
  return p.plan === 'founding' ? 'Founding member' : planName(p.interval);
}

/** "Locked in while you stay subscribed · 37 spots left" under the founding plan. */
export function foundingNote(plan: BillingPlanId, founding: FoundingInfo | null | undefined): string {
  if (plan !== 'founding' || !founding) return '';
  const spots = founding.spots_left === 1 ? '1 spot left' : `${founding.spots_left} spots left`;
  return `Locked in while you stay subscribed · ${spots}`;
}

export function perPeriod(interval: BillingInterval | null | undefined): string {
  return interval === 'year' ? 'year' : 'month';
}

/** "$9.99/month" */
export function shortPrice(p: Pick<BillingPlan, 'amount_cents' | 'currency' | 'interval'>): string {
  return `${formatMoney(p.amount_cents, p.currency)}/${perPeriod(p.interval)}`;
}

export function trialEndDate(trialDays: number, now: Date = new Date()): Date | null {
  if (!trialDays || trialDays <= 0) return null;
  return new Date(now.getTime() + trialDays * 86_400_000);
}

export function longDate(d: Date | string | number | null | undefined): string {
  if (d == null) return '';
  const date = d instanceof Date ? d : new Date(d);
  return Number.isNaN(date.getTime()) ? '' : format(date, 'MMMM d, yyyy');
}

/** The terms shown right next to the subscribe button, one sentence per entry. */
export function renewalTerms(plan: BillingPlan, trialDays: number, now: Date = new Date()): string[] {
  const price = formatMoney(plan.amount_cents, plan.currency);
  const per = perPeriod(plan.interval);
  const lines: string[] = [];
  const trialEnd = trialEndDate(trialDays, now);
  if (trialEnd) {
    lines.push(
      `Free for ${trialDays} days. Unless you cancel before ${longDate(trialEnd)}, your subscription starts automatically and you'll be charged ${price} plus applicable tax on ${longDate(trialEnd)}, then every ${per}.`
    );
  } else {
    lines.push(`You'll be charged ${price} plus applicable tax today, then every ${per}.`);
  }
  lines.push(
    `Your subscription renews automatically every ${per} until you cancel. We'll email you before any price change.`
  );
  lines.push(
    `Cancel anytime online in ${CANCEL_PATH}. Cancelling stops future charges; you keep Premium until the end of the period you've paid for.`
  );
  lines.push('Payments are non-refundable except as described in the Subscription Terms.');
  return lines;
}

/** Label of the separate, unticked consent checkbox. */
export function consentLabel(plan: BillingPlan, trialDays: number): string {
  const price = formatMoney(plan.amount_cents, plan.currency);
  const per = perPeriod(plan.interval);
  const when = trialDays > 0 ? `after the ${trialDays}-day free trial ` : '';
  return `I agree that my subscription renews automatically and that I'll be charged ${price} plus tax ${when}every ${per} until I cancel.`;
}
