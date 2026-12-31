-- Paid subscriptions (web: Stripe; iOS: Apple, wave 2) and the billing event log.
--
-- The backend (service role) writes both tables from signed provider webhooks
-- (backend/app/routers/billing.py, services/stripe_billing.py). The account tier itself
-- stays in GoTrue app_metadata, set by services/entitlements.py from these rows.
-- Users can read only their own subscriptions; nobody but the service role writes.
-- Rows go away with the account (ON DELETE CASCADE to auth.users and athletes).
--
-- Backward-compatible: nothing existing reads these tables, and without STRIPE_* config
-- nothing writes them.

do $$
begin
  create type public.subscription_provider as enum ('stripe', 'apple');
exception
  when duplicate_object then null;
end $$;

create table if not exists public.subscriptions (
  id                        uuid primary key default gen_random_uuid(),
  user_id                   uuid not null references auth.users (id) on delete cascade,
  athlete_id                uuid references public.athletes (id) on delete cascade,
  provider                  public.subscription_provider not null,
  -- Stripe subscription id (sub_...) or Apple originalTransactionId.
  provider_subscription_id  text not null,
  -- Stripe customer id (cus_...); null for Apple.
  provider_customer_id      text,
  -- Provider status as-is (Stripe: trialing, active, past_due, unpaid, canceled,
  -- incomplete, incomplete_expired, paused). entitlements.PAID_STATUSES grant premium.
  status                    text not null,
  price_id                  text,
  plan                      text check (plan is null or plan in ('monthly', 'annual')),
  billing_interval          text check (billing_interval is null or billing_interval in ('month', 'year')),
  amount_cents              integer check (amount_cents is null or amount_cents >= 0),
  currency                  text,
  cancel_at_period_end      boolean not null default false,
  current_period_end        timestamptz,
  trial_end                 timestamptz,
  started_at                timestamptz,
  canceled_at               timestamptz,
  ended_at                  timestamptz,
  -- When the user ticked the separate automatic-renewal consent box, and which terms.
  consent_at                timestamptz,
  consent_terms_version     text,
  -- When the backend last read this subscription from the provider. A write from an
  -- older read is skipped, so concurrent webhook deliveries can't store a stale status.
  synced_at                 timestamptz not null default now(),
  created_at                timestamptz not null default now(),
  updated_at                timestamptz not null default now(),
  unique (provider, provider_subscription_id)
);

create index if not exists subscriptions_user on public.subscriptions (user_id);
create index if not exists subscriptions_customer on public.subscriptions (provider_customer_id)
  where provider_customer_id is not null;
-- Reminder sweeps: trials ending soon, annual renewals coming up.
create index if not exists subscriptions_trial_end on public.subscriptions (trial_end)
  where status = 'trialing';
create index if not exists subscriptions_period_end on public.subscriptions (current_period_end)
  where cancel_at_period_end = false;

alter table public.subscriptions enable row level security;

drop policy if exists subscriptions_select_own on public.subscriptions;
create policy subscriptions_select_own
  on public.subscriptions
  for select
  to authenticated
  using (user_id = (select auth.uid()));

revoke all on table public.subscriptions from anon;
revoke all on table public.subscriptions from authenticated;
grant select on table public.subscriptions to authenticated;

select public.apply_oauth_write_guard('public.subscriptions');

-- Processed webhook events (evt:<id>) and sent billing emails (mail:<kind>:...), each
-- claimed once so retries and replicas never apply an event or send an email twice.
-- No user data beyond provider ids; service role only.
create table if not exists public.billing_events (
  event_id    text primary key,
  type        text not null,
  created_at  timestamptz not null default now()
);

create index if not exists billing_events_created on public.billing_events (created_at);

alter table public.billing_events enable row level security;
revoke all on table public.billing_events from anon;
revoke all on table public.billing_events from authenticated;

select public.apply_oauth_write_guard('public.billing_events');
