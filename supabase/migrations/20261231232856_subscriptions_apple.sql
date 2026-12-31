-- Apple in-app purchase (StoreKit 2) rows in public.subscriptions (U15b).
--
-- provider = 'apple' rows already fit the table: provider_subscription_id holds the
-- originalTransactionId, price_id the App Store product id, provider_customer_id stays
-- null. Apple statuses stored in `status`: active, trialing, past_due (billing grace
-- period: keeps access), billing_retry, expired, revoked (refunded / Family Sharing
-- removed). entitlements.PAID_STATUSES (active, trialing, past_due) grant Premium.
--
-- `environment` records where the purchase was made: 'Production', or 'Sandbox' for App
-- Review, TestFlight and sandbox testers, so sandbox rows can be told apart and removed.
-- Null for Stripe rows. Backward-compatible: nullable, nothing existing reads it.

alter table public.subscriptions
  add column if not exists environment text;

do $$
begin
  alter table public.subscriptions
    add constraint subscriptions_environment_check
    check (environment is null or environment in ('Production', 'Sandbox'));
exception
  when duplicate_object then null;
end $$;

-- The expiry sweep (services/apple_iap.py) looks for paid Apple rows past their period.
create index if not exists subscriptions_apple_period_end
  on public.subscriptions (current_period_end)
  where provider = 'apple';
